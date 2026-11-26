"""VME-EASIROC モジュール 1 台の制御 (スロー制御・HV・モニタ ADC・DAQ モード)。

旧 VME_EASIROC.py の移植。FPGA への書き込み手順は旧コードと同じにしてある。
データの読み出し (TCP) は readout.py が担当する。
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from pathlib import Path

from .rbcp import RBCP
from .slow_control import RegisterSettings

log = logging.getLogger(__name__)


class Address:
    """FPGA レジスタのアドレス (ファームウェア ver. 2016-05-23 系)。"""
    DIRECT_CONTROL = 0x0000_0000
    SLOW_CONTROL_1 = 0x0000_0003
    READ_REGISTER_1 = 0x0000_003C
    SLOW_CONTROL_2 = 0x0000_003D
    READ_REGISTER_2 = 0x0000_0076
    STATUS = 0x0000_0077
    SELECTABLE_LOGIC = 0x0000_0078
    TRIGGER_WIDTH = 0x0000_0088
    TIME_WINDOW = 0x0000_0100
    PEDESTAL_SUPPRESSION = 0x0000_1000
    HV_CONTROL = 0x0001_0000
    MONITOR_ADC = 0x0001_0010
    MONITOR_ADC_DATA = 0x0001_0020
    USR_CLK_OUT = 0x0001_0030
    STP_MODE = 0x0001_0034
    TEST_PIN = 0x0001_0040
    TEST_CHARGE = 0x0001_0044
    TRIGGER_VALUES = 0x0001_0100
    TRIGGER_PLA = 0x0001_0200
    VERSION = 0xF000_0000


class StatusBit:
    """STATUS レジスタのビット。"""
    DAQ_MODE = 0x01
    SEND_ADC = 0x02
    SEND_TDC = 0x04
    SEND_SCALER = 0x08
    SEND_STP = 0x10
    NEW_FORMAT = 0x80


class MonitorChannel:
    """モニタ ADC のチャンネル番号。"""
    TEMPERATURE_2 = 0
    INPUT_DAC_1 = 1
    INPUT_DAC_2 = 2
    HV = 3
    CURRENT = 4
    TEMPERATURE_1 = 5


HV_MAX = 90.0


@dataclass
class ReadoutOptions:
    """データに含める項目 (旧 .rc ファイルの adc/tdc/scaler/stp に相当)。"""
    adc: bool = True
    tdc: bool = False
    scaler: bool = True
    stp: bool = True

    def status_bits(self) -> int:
        bits = StatusBit.NEW_FORMAT  # 旧フォーマットはサポートしない
        if self.adc:
            bits |= StatusBit.SEND_ADC
        if self.tdc:
            bits |= StatusBit.SEND_TDC
        if self.scaler:
            bits |= StatusBit.SEND_SCALER
        if self.stp:
            bits |= StatusBit.SEND_STP
        return bits


@dataclass
class ChipControl:
    """EASIROC チップ 1 個分のダイレクト制御ビット。"""
    raz_chn: bool = False
    val_evt: bool = True
    reset_pa: bool = True
    pwr_on: bool = True
    select_sc: bool = True
    load_sc: bool = False
    rstb_sr: bool = True
    rstb_read: bool = True

    def to_byte(self) -> int:
        bits = [self.rstb_read, self.rstb_sr, self.load_sc, self.select_sc,
                self.pwr_on, self.reset_pa, self.val_evt, self.raz_chn]  # MSB -> LSB
        return sum(1 << (7 - i) for i, on in enumerate(bits) if on)


@dataclass
class MonitorReading:
    hv_v: float
    current_ua: float
    temperature1_c: float
    temperature2_c: float


@dataclass
class EasirocModule:
    """VME-EASIROC 1 台。name は 'parent' / 'child' など。"""
    name: str
    host: str
    register_dir: Path
    common_dir: Path
    tcp_port: int = 24
    udp_port: int = 4660
    readout: ReadoutOptions = field(default_factory=ReadoutOptions)
    stp_mode: int = 0

    def __post_init__(self) -> None:
        self.rbcp = RBCP(self.host, self.udp_port)
        self.settings = RegisterSettings(self.register_dir, self.common_dir)
        self.chips = [ChipControl(), ChipControl()]
        self.start_cycle = [False, False]
        self.hv_setpoint: float | None = None  # 最後に設定した HV (不明なら None)

    def close(self) -> None:
        self.rbcp.close()

    # ---- 設定の送信 --------------------------------------------------------------

    def reload_settings(self) -> None:
        """YAML を読み直す (エラーなら例外。その場合は元の設定のまま)。"""
        self.settings = RegisterSettings(self.register_dir, self.common_dir)

    def initialize(self) -> None:
        """接続直後の初期化: DAQ モードを抜けてから全設定を送る。"""
        self.set_daq_mode(False, readout=ReadoutOptions(False, False, False, False), new_format=False)
        self.configure()

    def configure(self) -> None:
        """YAML の内容をすべて FPGA / EASIROC に送る (旧 slowcontrol_only + setStpMode)。"""
        self.send_slow_control()
        self.send_probe_register()
        self.send_read_register()
        self.send_pedestal_suppression()
        self.send_selectable_logic()
        self.send_trigger_pla()
        self.send_trigger_width()
        self.send_time_window()
        self.send_usr_clk_out()
        self.send_trigger_values()
        self.send_stp_mode(self.stp_mode)
        log.info("%s: configuration sent", self.name)

    def send_slow_control(self) -> None:
        for chip in self.chips:
            chip.select_sc = True
        s = self.settings
        self._load_shift_registers(s.slow_control_bytes(0), s.slow_control_bytes(1))

    def send_probe_register(self) -> None:
        for chip in self.chips:
            chip.select_sc = False
        s = self.settings
        self._load_shift_registers(s.probe_bytes(0), s.probe_bytes(1))

    def send_read_register(self) -> None:
        self._pulse_rstb_read()
        for chip, address in enumerate((Address.READ_REGISTER_1, Address.READ_REGISTER_2)):
            channel = self.settings.read_register(chip)
            if channel >= 0:
                self.rbcp.write(address, channel)

    def send_pedestal_suppression(self) -> None:
        self.rbcp.write16(Address.PEDESTAL_SUPPRESSION, self.settings.pedestal_suppression_words())

    def send_selectable_logic(self) -> None:
        self.rbcp.write(Address.SELECTABLE_LOGIC, self.settings.selectable_logic_bytes())

    def send_trigger_pla(self) -> None:
        pla = self.settings.trigger_pla
        base = Address.TRIGGER_PLA
        self.rbcp.write(base + 0, pla.cmd)
        self.rbcp.write(base + 1, pla.channel)
        self.rbcp.write(base + 2, pla.c_moni1)
        self.rbcp.write(base + 3, pla.c_moni2)
        self.rbcp.write32(base + 4, pla.and_logic_ch1x)
        self.rbcp.write32(base + 68, pla.and_logic_ch2x)
        # OR ロジックは ch1x / ch2x が 4 byte ずつ交互に並ぶ
        for i in range(4):
            self.rbcp.write32(base + 132 + 8 * i, pla.or_logic_ch1x[i])
        for i in range(4):
            self.rbcp.write32(base + 136 + 8 * i, pla.or_logic_ch2x[i])

    def send_trigger_width(self) -> None:
        self.rbcp.write(Address.TRIGGER_WIDTH, self.settings.trigger_width_byte())

    def send_time_window(self) -> None:
        self.rbcp.write16(Address.TIME_WINDOW, [self.settings.time_window_ns])

    def send_usr_clk_out(self) -> None:
        self.rbcp.write(Address.USR_CLK_OUT, self.settings.usr_clk_out_code())

    def send_trigger_values(self) -> None:
        self.rbcp.write(Address.TRIGGER_VALUES, self.settings.trigger_mode())
        self.rbcp.write(Address.TRIGGER_VALUES + 1, self.settings.trigger_delays())

    def send_stp_mode(self, mode: int) -> None:
        self.stp_mode = mode
        self.rbcp.write(Address.STP_MODE, mode)

    def send_trigger_mode(self, mode: int) -> None:
        self.rbcp.write(Address.TRIGGER_VALUES, mode)

    def send_trigger_delay(self, delay: int) -> None:
        self.rbcp.write(Address.TRIGGER_VALUES + 1, delay)

    def send_test_pin(self, value: int) -> None:
        self.rbcp.write(Address.TEST_PIN, value)

    def send_test_charge(self, value: int) -> None:
        """0: CAL2 (default), 1: CAL1, 2: CAL2+CAL1。"""
        self.rbcp.write(Address.TEST_CHARGE, value)

    def inject_test_charge_to(self, channel: int) -> None:
        """テスト電荷を入れるチャンネルを選んでスロー制御を送り直す。負の値で全チャンネル OFF。"""
        if channel > 63:
            raise ValueError("channel must be < 64")
        name = "DisablePA & In_calib_EN"
        for chip in range(2):
            pattern = [0] * 32
            if channel >= 0 and channel // 32 == chip:
                pattern[channel % 32] = 1
            self.settings.set_chip_register(chip, name, pattern)
        self.send_slow_control()

    # ---- ダイレクト制御 (EASIROC へのシフトレジスタ書き込み手順) --------------------

    def _send_direct_control(self) -> None:
        cycle = (int(self.start_cycle[1]) << 1) | int(self.start_cycle[0])
        self.rbcp.write(Address.DIRECT_CONTROL,
                        [self.chips[0].to_byte(), self.chips[1].to_byte(), cycle])

    def _load_shift_registers(self, chip1_bytes: list[int], chip2_bytes: list[int]) -> None:
        """スロー制御またはプローブのビット列を 2 チップに書き込んでロードする。"""
        for chip in self.chips:
            chip.load_sc = False
            chip.rstb_sr = True
        self.start_cycle = [False, False]
        self._send_direct_control()

        self.rbcp.write(Address.SLOW_CONTROL_1, chip1_bytes)
        self.rbcp.write(Address.SLOW_CONTROL_2, chip2_bytes)

        self.start_cycle = [True, True]
        self._send_direct_control()
        time.sleep(0.1)

        for chip in self.chips:
            chip.load_sc = True
        self.start_cycle = [False, False]
        self._send_direct_control()

        for chip in self.chips:
            chip.load_sc = False
        self._send_direct_control()

    def _pulse_rstb_read(self) -> None:
        for chip in self.chips:
            chip.rstb_read = False
        self._send_direct_control()
        for chip in self.chips:
            chip.rstb_read = True
        self._send_direct_control()

    # ---- DAQ モード ---------------------------------------------------------------

    def set_daq_mode(self, on: bool, readout: ReadoutOptions | None = None,
                     new_format: bool = True) -> None:
        bits = (readout or self.readout).status_bits()
        if not new_format:
            bits &= ~StatusBit.NEW_FORMAT
        if on:
            bits |= StatusBit.DAQ_MODE
        self.rbcp.write(Address.STATUS, bits)

    # ---- HV とモニタ ADC ------------------------------------------------------------

    def set_hv(self, volts: float) -> None:
        """HV を 1 回で設定する (ランプは hv.py の ramp_hv を使う)。"""
        if not 0.0 <= volts <= HV_MAX:
            raise ValueError(f"HV must be 0..{HV_MAX} V")
        self._init_monitor_adc()
        slope, offset = self.settings.calibration["HVControl"]
        dac = int(volts * slope + offset)
        log.debug("%s: HV %.2f V (DAC %d)", self.name, volts, dac)
        self.rbcp.write(Address.HV_CONTROL, dac // 256)
        self.rbcp.write(Address.HV_CONTROL + 1, dac % 256)
        self.rbcp.write(Address.HV_CONTROL + 2, 1)
        self.hv_setpoint = volts

    def shutdown_hv(self) -> None:
        """HV 電源をオフにする (ファームウェアの shutdown 信号)。"""
        self.rbcp.write(Address.HV_CONTROL + 3, 0)
        self.hv_setpoint = 0.0

    def read_monitor(self) -> MonitorReading:
        self._init_monitor_adc()
        return MonitorReading(
            hv_v=self._read_monitor_adc(MonitorChannel.HV),
            current_ua=self._read_monitor_adc(MonitorChannel.CURRENT),
            temperature1_c=self._read_monitor_adc(MonitorChannel.TEMPERATURE_1),
            temperature2_c=self._read_monitor_adc(MonitorChannel.TEMPERATURE_2),
        )

    def read_hv_and_current(self) -> tuple[float, float]:
        self._init_monitor_adc()
        return (self._read_monitor_adc(MonitorChannel.HV),
                self._read_monitor_adc(MonitorChannel.CURRENT))

    def _init_monitor_adc(self) -> None:
        """モニタ ADC のレートを 50 Hz に設定する (旧 send_madc_control)。"""
        self.rbcp.write(Address.MONITOR_ADC, 248)
        time.sleep(0.01)
        self.rbcp.write(Address.MONITOR_ADC + 1, 0)

    def _read_monitor_adc(self, channel: int) -> float:
        cal = self.settings.calibration["MonitorADC"]
        self.rbcp.write(Address.MONITOR_ADC, channel)
        time.sleep(0.01)
        self.rbcp.write(Address.MONITOR_ADC + 1, 1)
        self.rbcp.write(Address.MONITOR_ADC, 240)
        time.sleep(0.05)
        self.rbcp.write(Address.MONITOR_ADC + 1, 0)
        time.sleep(0.01)
        high = self.rbcp.read(Address.MONITOR_ADC_DATA, 1)[0]
        low = self.rbcp.read(Address.MONITOR_ADC_DATA + 1, 1)[0]
        raw = high * 256 + low

        if channel == MonitorChannel.HV:
            return cal["HV"] * raw + cal["HVOffset"]
        if channel == MonitorChannel.CURRENT:
            return cal["Current"] * raw
        if channel in (MonitorChannel.TEMPERATURE_1, MonitorChannel.TEMPERATURE_2):
            return cal["Temperature"] * raw / 65535 / 2.4 - 273
        return cal["InputDac"] * raw

    # ---- その他 -----------------------------------------------------------------

    def firmware_version(self) -> str:
        data = self.rbcp.read(Address.VERSION, 6)
        major, minor = data[0] >> 4, data[0] & 0x0F
        hotfix, patch = data[1] >> 4, data[1] & 0x0F
        date = data[2:6].hex()  # BCD: YYYYMMDD
        return f"v{major}.{minor}.{hotfix}-p{patch} ({date[0:4]}-{date[4:6]}-{date[6:8]})"
