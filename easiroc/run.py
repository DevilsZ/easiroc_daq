"""ラン制御: 複数モジュールの DAQ 開始・停止とファイルの切り替え。

1 ファイル (サブラン) の流れ:
  1. 全モジュールに TCP 接続し、溜まっている古いデータを捨てる
  2. 子機を先に DAQ モードにし、最後に親機を DAQ モードにする
     (子機は親機のトリガーで動くので、子機が準備できてから親機を動かす)
  3. 親機が events_per_file イベント読んだら (または停止ボタンで) 親機を止める
  4. 子機は child_drain_s 秒、残りのデータを待ってから止める
  5. (設定があれば) HV・電流・温度を記録して次のファイルへ

イベントの対応付けはクロックではなく、各イベントの nev と PC 受信時刻で
オフラインに行う (sync.py)。
"""

from __future__ import annotations

import csv
import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path

import yaml

from .config import LEADER, RunDefaults
from .module import EasirocModule
from .readout import EventReader, ReaderStats

log = logging.getLogger(__name__)


class RunState(Enum):
    IDLE = "idle"
    RUNNING = "running"
    STOPPING = "stopping"
    FINISHED = "finished"
    FAILED = "failed"


@dataclass
class RunStatus:
    """GUI などに見せるための現在の状態 (コピー)。"""
    state: RunState = RunState.IDLE
    name: str = ""
    file_index: int = 0
    files_done: int = 0
    started_at: float = 0.0
    message: str = ""
    readers: dict[str, ReaderStats] = field(default_factory=dict)
    total_events: dict[str, int] = field(default_factory=dict)


def file_stem(output_dir: Path, run_name: str, module: str, index: int) -> Path:
    return output_dir / f"{run_name}_{module}_{index}"


class RunController:
    def __init__(self, modules: dict[str, EasirocModule], run_name: str, settings: RunDefaults,
                 extra_info: dict | None = None):
        if LEADER not in modules:
            raise ValueError(f"module '{LEADER}' is required")
        self.modules = modules
        self.run_name = run_name
        self.settings = settings
        self.extra_info = extra_info or {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._readers: dict[str, EventReader] = {}
        self._status = RunStatus(name=run_name)
        self._lock = threading.Lock()

    # ---- 公開 API --------------------------------------------------------------

    def start(self) -> None:
        """ラン開始。出力ファイルが既にあれば FileExistsError (上書きはしない)。"""
        out = self.settings.output_dir
        out.mkdir(parents=True, exist_ok=True)
        existing = sorted(out.glob(f"{self.run_name}_*"))
        if existing:
            raise FileExistsError(f"run '{self.run_name}' already exists in {out} ({existing[0].name} ...)")
        self._write_run_info()
        with self._lock:
            self._status = RunStatus(state=RunState.RUNNING, name=self.run_name,
                                     started_at=time.time(),
                                     total_events={n: 0 for n in self.modules})
        self._thread = threading.Thread(target=self._run, name="run-controller", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        """ラン停止を要求する (いま書いているファイルを閉じてから終わる)。"""
        self._stop.set()
        with self._lock:
            if self._status.state == RunState.RUNNING:
                self._status.state = RunState.STOPPING
        leader = self._readers.get(LEADER)
        if leader is not None:
            leader.request_stop(0.0)

    def wait(self, timeout: float | None = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout)

    def is_active(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def status(self) -> RunStatus:
        with self._lock:
            s = self._status
            return RunStatus(
                state=s.state, name=s.name, file_index=s.file_index, files_done=s.files_done,
                started_at=s.started_at, message=s.message,
                readers={n: ReaderStats(**vars(r.stats)) for n, r in self._readers.items()},
                total_events=dict(s.total_events),
            )

    # ---- ラン本体 ----------------------------------------------------------------

    def _run(self) -> None:
        consecutive_errors = 0
        index = 0
        while not self._stop.is_set():
            if self.settings.n_files and index >= self.settings.n_files:
                break
            self._set_status(file_index=index, message=f"file {index}")
            try:
                self._take_one_file(index)
                consecutive_errors = 0
                with self._lock:
                    self._status.files_done += 1
            except Exception as error:  # noqa: BLE001  ランを続けるかどうかをここで判断する
                consecutive_errors += 1
                log.error("file %d failed (%d in a row): %s", index, consecutive_errors, error)
                self._set_status(message=f"error in file {index}: {error}")
                if consecutive_errors >= self.settings.max_consecutive_errors:
                    self._finish(RunState.FAILED, f"stopped after {consecutive_errors} errors: {error}")
                    return
                time.sleep(2.0)
            index += 1
            if self.settings.record_monitor:
                self._record_monitor(index)
        self._finish(RunState.FINISHED, "finished")

    def _take_one_file(self, index: int) -> None:
        out = self.settings.output_dir
        readers: dict[str, EventReader] = {}
        for name, module in self.modules.items():  # 子機が先、親機が最後の順
            stem = file_stem(out, self.run_name, name, index)
            readers[name] = EventReader(
                name=name, host=module.host, port=module.tcp_port,
                dat_path=stem.with_suffix(".dat"), ts_path=stem.with_suffix(".ts.csv"),
                max_events=self.settings.events_per_file if name == LEADER else None,
            )
        self._readers = readers
        followers = [n for n in readers if n != LEADER]

        try:
            for reader in readers.values():
                reader.connect()
                reader.start()  # 受信を先に始めておくと、最初のイベントの受信時刻も正確になる
            for name in followers + [LEADER]:  # 子機 → 親機の順で DAQ 開始
                self.modules[name].set_daq_mode(True)
            log.info("file %d: DAQ started (%s)", index, ", ".join(followers + [LEADER]))

            self._wait_until_leader_done(readers)
        finally:
            self._stop_all(readers, followers)

        with self._lock:
            for name, reader in readers.items():
                self._status.total_events[name] += reader.stats.events
            self._readers = {}  # 以後の status() で二重に数えないように
        errors = [f"{n}: {r.error}" for n, r in readers.items() if r.error is not None]
        if errors:
            raise RuntimeError("; ".join(errors))
        counts = ", ".join(f"{n}={r.stats.events}" for n, r in readers.items())
        log.info("file %d: done (%s)", index, counts)

    def _wait_until_leader_done(self, readers: dict[str, EventReader]) -> None:
        leader = readers[LEADER]
        while leader.is_alive():
            if any(r.error is not None for r in readers.values()):
                return
            if self._stop.is_set():
                leader.request_stop(0.0)
            leader.join(0.2)

    def _stop_all(self, readers: dict[str, EventReader], followers: list[str]) -> None:
        """親機を止め、子機の残りデータを待ってから止める。途中で失敗しても全部止める。"""
        leader = readers[LEADER]
        leader.request_stop(0.0)
        self._safe_daq_off(LEADER)
        leader.join(10.0)
        for name in followers:
            readers[name].request_stop(self.settings.child_drain_s)
        for name in followers:
            readers[name].join(self.settings.child_drain_s + 10.0)
            self._safe_daq_off(name)
        for reader in readers.values():
            try:
                reader.discard_pending()
            except OSError:
                pass
            reader.close()

    def _safe_daq_off(self, name: str) -> None:
        try:
            self.modules[name].set_daq_mode(False)
        except Exception:  # noqa: BLE001
            log.exception("%s: failed to leave DAQ mode", name)

    # ---- 記録 --------------------------------------------------------------------

    def _write_run_info(self) -> None:
        info = {
            "run_name": self.run_name,
            "start": datetime.now().astimezone().isoformat(),
            "events_per_file": self.settings.events_per_file,
            "n_files": self.settings.n_files,
            "modules": {
                n: {"host": m.host, "register_dir": str(m.register_dir),
                    "readout": vars(m.readout), "stp_mode": m.stp_mode,
                    "hv_setpoint": m.hv_setpoint}
                for n, m in self.modules.items()
            },
            **self.extra_info,
        }
        path = self.settings.output_dir / f"{self.run_name}_run.yml"
        with open(path, "w", encoding="utf-8") as f:
            yaml.safe_dump(info, f, allow_unicode=True, sort_keys=False)

    def _record_monitor(self, next_index: int) -> None:
        """DAQ を止めている間に HV・電流・温度を読んで CSV に追記する。"""
        path = self.settings.output_dir / f"{self.run_name}_monitor.csv"
        new_file = not path.exists()
        rows = []
        for name, module in self.modules.items():
            try:
                m = module.read_monitor()
                rows.append([datetime.now().astimezone().isoformat(), next_index - 1, name,
                             f"{m.hv_v:.3f}", f"{m.current_ua:.3f}",
                             f"{m.temperature1_c:.2f}", f"{m.temperature2_c:.2f}"])
            except Exception as error:  # noqa: BLE001  モニタの失敗でランは止めない
                log.warning("%s: monitor read failed: %s", name, error)
        with open(path, "a", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            if new_file:
                writer.writerow(["time", "file", "module", "hv_v", "current_ua", "temp1_c", "temp2_c"])
            writer.writerows(rows)

    def _set_status(self, **changes) -> None:
        with self._lock:
            for key, value in changes.items():
                setattr(self._status, key, value)

    def _finish(self, state: RunState, message: str) -> None:
        self._set_status(state=state, message=message)
        log.info("run %s: %s", self.run_name, message)
