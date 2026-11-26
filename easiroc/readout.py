"""TCP でイベントデータを受け取り、ファイルに書き出す読み出しスレッド。

1 モジュールにつき 1 つの EventReader を使う。書き出すファイルは 2 つ:
  *.dat     … 受け取ったバイト列そのもの (旧 DAQ と同じ形式。easiroc_decorder でそのまま読める)
  *.ts.csv  … イベントごとの「PC が受け取った時刻」とファームウェアのイベント番号 (nev)
              親機・子機の対応付け (sync.py) に使う。

データ形式 (new format):
  ヘッダ 1 word:  0xFF7C_0000 | 本体の word 数
  本体 N word:    すべて最上位ビットが 1。STP ワードは上位 8 bit が 0xC3 で、
                  その 1 つ目の下位 12 bit がイベント番号 (nev)。
"""

from __future__ import annotations

import logging
import select
import socket
import struct
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

log = logging.getLogger(__name__)

HEADER_MAGIC = 0xFF7C_0000
HEADER_MAGIC_MASK = 0xFFFF_0000
LENGTH_MASK = 0x0000_0FFF
STP_PREFIX = 0xC3
NEV_MASK = 0x0FFF
NO_NEV = -1

POLL_INTERVAL_S = 0.2  # 停止要求を確認する間隔
PARTIAL_EVENT_TIMEOUT_S = 5.0  # イベントの途中でデータが途切れたらエラーにするまでの時間
FLUSH_INTERVAL_S = 1.0  # ファイルをディスクに書き出す間隔


class DataFormatError(IOError):
    pass


def event_length(header_word: int) -> int:
    """ヘッダ word から本体の word 数を返す。ヘッダでなければ DataFormatError。"""
    if header_word & HEADER_MAGIC_MASK != HEADER_MAGIC:
        raise DataFormatError(f"invalid header word 0x{header_word:08X}")
    return header_word & LENGTH_MASK


def parse_body(body: bytes) -> int:
    """本体を検査し、イベント番号 nev を返す (STP が無ければ -1)。"""
    words = struct.unpack(f">{len(body) // 4}I", body)
    nev = NO_NEV
    for word in words:
        if not word & 0x8000_0000:
            raise DataFormatError(f"invalid data word 0x{word:08X}")
        if nev == NO_NEV and word >> 24 == STP_PREFIX:
            nev = word & NEV_MASK
    return nev


@dataclass
class ReaderStats:
    events: int = 0
    last_nev: int = NO_NEV
    last_event_ns: int = 0
    bytes: int = 0


class EventReader:
    """1 モジュール分の読み出しスレッド。

    使い方:
        reader = EventReader(...); reader.connect(); (DAQ モード ON); reader.start()
        ... reader.request_stop(after_s) ; reader.join()
    """

    def __init__(self, name: str, host: str, port: int, dat_path: Path, ts_path: Path,
                 max_events: int | None = None, connect_timeout_s: float = 3.0):
        self.name = name
        self.host = host
        self.port = port
        self.dat_path = dat_path
        self.ts_path = ts_path
        self.max_events = max_events
        self.connect_timeout_s = connect_timeout_s
        self.stats = ReaderStats()
        self.error: Exception | None = None
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop_at: float | None = None  # time.monotonic() でこの時刻以降、データが途切れたら終了
        self._lock = threading.Lock()

    # ---- 制御 --------------------------------------------------------------------

    def connect(self) -> None:
        self._sock = socket.create_connection((self.host, self.port), timeout=self.connect_timeout_s)
        self._sock.settimeout(POLL_INTERVAL_S)
        discarded = self.discard_pending()
        if discarded:
            log.info("%s: discarded %d stale bytes", self.name, discarded)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name=f"reader-{self.name}", daemon=True)
        self._thread.start()

    def request_stop(self, after_s: float = 0.0) -> None:
        """after_s 秒後に、次のイベントの区切りで読み出しを終える。"""
        with self._lock:
            stop_at = time.monotonic() + after_s
            if self._stop_at is None or stop_at < self._stop_at:
                self._stop_at = stop_at

    def join(self, timeout: float | None = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout)

    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def discard_pending(self, idle_s: float = 0.1) -> int:
        """ソケットに溜まっているデータを読み捨てる (DAQ 開始前・終了後に使う)。"""
        total = 0
        while self._sock is not None and select.select([self._sock], [], [], idle_s)[0]:
            chunk = self._sock.recv(65536)
            if not chunk:
                break
            total += len(chunk)
        return total

    def close(self) -> None:
        if self._sock is not None:
            self._sock.close()
            self._sock = None

    # ---- スレッド本体 ----------------------------------------------------------------

    def _run(self) -> None:
        try:
            with open(self.dat_path, "wb") as dat, open(self.ts_path, "w", encoding="utf-8") as ts:
                ts.write(f"# module={self.name} host={self.host} "
                         f"wall_start={datetime.now().astimezone().isoformat()} "
                         f"mono_start_ns={time.monotonic_ns()}\n")
                ts.write("event,nev,mono_ns\n")
                self._read_events(dat, ts)
        except Exception as error:  # noqa: BLE001  エラーは RunController に渡す
            self.error = error
            log.error("%s: readout stopped by error: %s", self.name, error)

    def _read_events(self, dat, ts) -> None:
        last_flush = time.monotonic()
        while self.max_events is None or self.stats.events < self.max_events:
            # 停止時刻を過ぎたら、データが続いていてもイベントの区切りで止める
            # (親機の DAQ を止めた後も、子機にはトリガーが来続けることがあるため)
            if self._should_stop(time.monotonic()):
                break
            header = self._receive(4, may_stop=True)
            if header is None:
                break
            received_ns = time.monotonic_ns()
            n_words = event_length(int.from_bytes(header, "big"))
            body = self._receive(4 * n_words, may_stop=False)
            nev = parse_body(body)

            dat.write(header)
            dat.write(body)
            ts.write(f"{self.stats.events},{nev},{received_ns}\n")

            s = self.stats
            s.events += 1
            s.last_nev = nev
            s.last_event_ns = received_ns
            s.bytes += 4 + len(body)

            if time.monotonic() - last_flush > FLUSH_INTERVAL_S:
                dat.flush()
                ts.flush()
                last_flush = time.monotonic()

    def _receive(self, n_bytes: int, may_stop: bool) -> bytes | None:
        """n_bytes を受け取るまで待つ。

        may_stop=True のとき (イベントの区切り) は停止要求があれば None を返す。
        イベントの途中で止まったときは一定時間待ってからエラーにする。
        """
        buffer = bytearray(n_bytes)
        view = memoryview(buffer)
        received = 0
        partial_since: float | None = None
        while received < n_bytes:
            try:
                n = self._sock.recv_into(view[received:])
            except socket.timeout:
                now = time.monotonic()
                if received == 0 and may_stop and self._should_stop(now):
                    return None
                if received > 0 or not may_stop:
                    partial_since = partial_since or now
                    if self._should_stop(now) and now - partial_since > PARTIAL_EVENT_TIMEOUT_S:
                        raise DataFormatError("event truncated (no data while stopping)")
                continue
            if n == 0:
                raise ConnectionError(f"{self.name}: connection closed by module")
            received += n
            partial_since = None
        return bytes(buffer)

    def _should_stop(self, now: float) -> bool:
        with self._lock:
            return self._stop_at is not None and now >= self._stop_at
