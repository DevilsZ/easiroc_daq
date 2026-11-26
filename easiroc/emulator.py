"""VME-EASIROC の簡易エミュレータ (ハードウェアなしでの動作確認・テスト用)。

RBCP (UDP) と データ (TCP) の両方を localhost で真似る。
  - RBCP: 書き込みをメモリに保存し、その記録 (write_log) をテストで旧コードと比較できる
  - HV / モニタ ADC: 設定した HV を読み返せる
  - データ: 共通のトリガー源 (ポアソン過程) で親機・子機が同時にイベントを出す。
           子機に「イベントの取りこぼし」「nev の余分なカウント」を確率で起こせる
           (象山データで見つかった nev のずれを再現するため)

単体起動:  python -m easiroc emulator --rate 5
"""

from __future__ import annotations

import logging
import random
import socket
import struct
import threading
import time
from dataclasses import dataclass, field

from .module import Address, MonitorChannel, StatusBit
from .rbcp import CMD_READ, CMD_WRITE, FLAG_ACK, HEADER

log = logging.getLogger(__name__)

DEFAULT_CALIBRATION = {
    "HVControl": [413.9, 747.8],
    "MonitorADC": {"HV": 0.00208, "HVOffset": 0.0355, "Current": 0.0364,
                   "InputDac": 0.00006866, "Temperature": 4500.0},
}


@dataclass
class EmulatorFaults:
    """子機に起こす異常の確率 (1 トリガーあたり)。"""
    drop_event: float = 0.0  # nev は進むがイベントを送らない (BUSY 中のトリガー)
    extra_count: float = 0.0  # nev だけ 1 つ余分に進む (ノイズ)


class TriggerSource:
    """平均 rate_hz のポアソン過程でトリガーを出し、登録されたモジュールに配る。"""

    def __init__(self, rate_hz: float, seed: int | None = None):
        self.rate_hz = rate_hz
        self._rng = random.Random(seed)
        self._targets: list[EmulatedModule] = []
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="trigger-source", daemon=True)

    def connect(self, module: EmulatedModule) -> None:
        self._targets.append(module)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(2.0)

    def _run(self) -> None:
        trigger_id = 0
        while not self._stop.wait(self._rng.expovariate(self.rate_hz)):
            trigger_id += 1
            for module in self._targets:
                module.on_trigger(trigger_id)


@dataclass
class EmulatedModule:
    name: str
    udp_port: int
    tcp_port: int
    host: str = "127.0.0.1"
    calibration: dict = field(default_factory=lambda: DEFAULT_CALIBRATION)
    faults: EmulatorFaults = field(default_factory=EmulatorFaults)
    seed: int | None = None

    def __post_init__(self) -> None:
        self.memory: dict[int, int] = {}
        self.write_log: list[tuple[int, bytes]] = []
        self.daq_on = False
        self.nev = 0
        self.events_sent = 0
        self.sent_triggers: list[list[int]] = []  # DAQ 開始ごとに、送ったイベントのトリガー番号 (テストの正解データ)
        self.hv_v = 0.0
        self._monitor_channel = 0
        self._rng = random.Random(self.seed)
        self._client: socket.socket | None = None
        self._send_lock = threading.Lock()
        self._stop = threading.Event()

        self._udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._udp.bind((self.host, self.udp_port))
        self._udp.settimeout(0.2)
        self._tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._tcp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._tcp.bind((self.host, self.tcp_port))
        self._tcp.listen(1)
        self._tcp.settimeout(0.2)
        self._threads = [
            threading.Thread(target=self._serve_rbcp, name=f"emu-rbcp-{self.name}", daemon=True),
            threading.Thread(target=self._serve_tcp, name=f"emu-tcp-{self.name}", daemon=True),
        ]
        for t in self._threads:
            t.start()

    def close(self) -> None:
        self._stop.set()
        for t in self._threads:
            t.join(2.0)
        self._udp.close()
        self._tcp.close()
        if self._client is not None:
            self._client.close()

    # ---- RBCP --------------------------------------------------------------------

    def _serve_rbcp(self) -> None:
        while not self._stop.is_set():
            try:
                packet, peer = self._udp.recvfrom(1024)
            except socket.timeout:
                continue
            except OSError:
                return
            ver, cmd, pid, length, address = HEADER.unpack_from(packet)
            payload = packet[HEADER.size:HEADER.size + length]
            if cmd == CMD_WRITE:
                self._write(address, payload)
                reply_data = payload
            elif cmd == CMD_READ:
                reply_data = bytes(self._read(address + i) for i in range(length))
            else:
                continue
            reply = HEADER.pack(ver, cmd | FLAG_ACK, pid, length, address) + reply_data
            self._udp.sendto(reply, peer)

    def _write(self, address: int, data: bytes) -> None:
        self.write_log.append((address, bytes(data)))
        for i, byte in enumerate(data):
            self.memory[address + i] = byte
        if address == Address.STATUS:
            self._set_daq(bool(data[0] & StatusBit.DAQ_MODE))
        elif address == Address.HV_CONTROL + 2 and data[0] == 1:
            dac = self.memory.get(Address.HV_CONTROL, 0) * 256 + self.memory.get(Address.HV_CONTROL + 1, 0)
            slope, offset = self.calibration["HVControl"]
            self.hv_v = max(0.0, (dac - offset) / slope)
        elif address == Address.HV_CONTROL + 3:
            self.hv_v = 0.0
        elif address == Address.MONITOR_ADC and data[0] < 16:
            self._monitor_channel = data[0]

    def _read(self, address: int) -> int:
        if address in (Address.MONITOR_ADC_DATA, Address.MONITOR_ADC_DATA + 1):
            raw = self._monitor_raw()
            return raw >> 8 if address == Address.MONITOR_ADC_DATA else raw & 0xFF
        if Address.VERSION <= address < Address.VERSION + 6:
            return [0x10, 0x00, 0x20, 0x16, 0x05, 0x23][address - Address.VERSION]
        return self.memory.get(address, 0)

    def _monitor_raw(self) -> int:
        cal = self.calibration["MonitorADC"]
        ch = self._monitor_channel
        if ch == MonitorChannel.HV:
            value = (self.hv_v - cal["HVOffset"]) / cal["HV"]
        elif ch == MonitorChannel.CURRENT:
            value = 0.05 * self.hv_v / cal["Current"]  # 41 V で約 2 uA
        elif ch in (MonitorChannel.TEMPERATURE_1, MonitorChannel.TEMPERATURE_2):
            value = (25.0 + 273) * 2.4 * 65535 / cal["Temperature"]
        else:
            value = 4.0 / cal["InputDac"]
        return max(0, min(0xFFFF, int(round(value))))

    def _set_daq(self, on: bool) -> None:
        if on and not self.daq_on:
            self.nev = 0  # 実機と同じく DAQ 開始でイベント番号は 0 に戻る
            self.sent_triggers.append([])
        self.daq_on = on

    # ---- データ -------------------------------------------------------------------

    def _serve_tcp(self) -> None:
        while not self._stop.is_set():
            try:
                client, _ = self._tcp.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            with self._send_lock:
                if self._client is not None:
                    self._client.close()
                self._client = client

    def on_trigger(self, trigger_id: int = 0) -> None:
        if not self.daq_on:
            return
        r = self._rng.random()
        if r < self.faults.drop_event:
            self.nev = (self.nev + 1) & 0xFFF
            return
        if r < self.faults.drop_event + self.faults.extra_count:
            self.nev = (self.nev + 1) & 0xFFF
        event = self._build_event(self.nev)
        self.nev = (self.nev + 1) & 0xFFF
        with self._send_lock:
            if self._client is None:
                return
            try:
                self._client.sendall(event)
                self.events_sent += 1
                self.sent_triggers[-1].append(trigger_id)
            except OSError:
                self._client = None

    def _build_event(self, nev: int) -> bytes:
        rng = self._rng
        words = []
        hit = rng.randrange(64)
        for ch in range(64):  # High gain ADC
            adc = 800 + int(rng.gauss(0, 5)) + (1500 if ch == hit else 0)
            words.append(0xC000_0000 | (ch << 16) | adc)
        for ch in range(64):  # Low gain ADC
            adc = 820 + int(rng.gauss(0, 3)) + (150 if ch == hit else 0)
            words.append(0xC040_0000 | (ch << 16) | adc)
        for ch in range(69):  # Scaler
            words.append(0xC200_0000 | (ch << 16) | rng.randrange(0x400))
        words += [0xC300_0000 | nev, 0xC300_0000, 0xC300_0000]  # STP (クロック無しなので 0)
        header = 0xFF7C_0000 | len(words)
        return struct.pack(f">{len(words) + 1}I", header, *words)


class EmulatorPair:
    """親機・子機のエミュレータと共通トリガーをまとめて起動する。"""

    PORTS = {"parent": (14660, 10024), "child": (24660, 20024)}  # (udp, tcp)

    def __init__(self, rate_hz: float = 5.0, faults: EmulatorFaults | None = None,
                 seed: int | None = None, ports: dict | None = None):
        ports = ports or self.PORTS
        self.trigger = TriggerSource(rate_hz, seed)
        self.modules = {
            name: EmulatedModule(name, udp, tcp, seed=None if seed is None else seed + i,
                                 faults=faults if name != "parent" and faults else EmulatorFaults())
            for i, (name, (udp, tcp)) in enumerate(ports.items())
        }
        for module in self.modules.values():
            self.trigger.connect(module)
        self.trigger.start()

    def close(self) -> None:
        self.trigger.stop()
        for module in self.modules.values():
            module.close()


def run_forever(rate_hz: float, faults: EmulatorFaults) -> None:
    pair = EmulatorPair(rate_hz, faults)
    print(f"Emulator running: rate={rate_hz} Hz  ports={EmulatorPair.PORTS}  (Ctrl+C to quit)")
    print("Use:  python -m easiroc gui --config daq_config.emulator.yml")
    try:
        while True:
            time.sleep(1.0)
    except KeyboardInterrupt:
        pass
    finally:
        pair.close()
