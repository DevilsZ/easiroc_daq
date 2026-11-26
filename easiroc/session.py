"""GUI と CLI が共通で使う操作のまとめ (接続・HV・モニタ・ラン)。

ここにある関数はどれも時間がかかる (通信・HV ランプ) ので、
GUI からはワーカースレッドで呼ぶこと。
"""

from __future__ import annotations

import logging
import threading

from .config import LEADER, DaqConfig, RunDefaults
from .hv import HVError, emergency_off, ramp_hv
from .module import EasirocModule, MonitorReading
from .run import RunController

log = logging.getLogger(__name__)


class DaqSession:
    def __init__(self, config: DaqConfig):
        self.config = config
        self.modules: dict[str, EasirocModule] = {}  # 接続・初期化済みのモジュール
        self.run: RunController | None = None
        self.hv_abort = threading.Event()  # HV ランプを途中で止めるためのフラグ

    # ---- 接続 --------------------------------------------------------------------

    def connect(self, name: str, configure: bool = True) -> str:
        """モジュールに接続して (configure=True なら) 全設定を送る。ファームウェア版を返す。"""
        if name in self.modules:
            self.modules.pop(name).close()
        module = self.config.create_module(name)
        try:
            version = module.firmware_version()
            if configure:
                module.initialize()
        except Exception:
            module.close()
            raise
        self.modules[name] = module
        log.info("%s: connected to %s, firmware %s", name, module.host, version)
        return version

    def reconfigure(self, name: str) -> None:
        """YAML を読み直して設定を送り直す。"""
        module = self.modules[name]
        module.reload_settings()
        module.configure()

    # ---- HV ----------------------------------------------------------------------

    def ramp_hv(self, name: str, target_v: float) -> float:
        self.hv_abort.clear()
        return ramp_hv(self.modules[name], target_v, self.config.ramp, abort=self.hv_abort)

    def hv_off(self, name: str) -> None:
        """ランプしながら 0 V にする。失敗したら一気に 0 V にする。"""
        module = self.modules[name]
        try:
            ramp_hv(module, 0.0, self.config.ramp)
        except Exception as error:  # noqa: BLE001
            log.error("%s: HV ramp-down failed (%s); forcing 0 V", name, error)
            emergency_off(module)

    def hv_off_all(self) -> None:
        self.hv_abort.set()
        for name in list(self.modules):
            self.hv_off(name)

    def read_monitor(self, name: str) -> MonitorReading:
        return self.modules[name].read_monitor()

    # ---- ラン --------------------------------------------------------------------

    def start_run(self, run_name: str, settings: RunDefaults) -> RunController:
        if self.run is not None and self.run.is_active():
            raise RuntimeError("a run is already active")
        if LEADER not in self.modules:
            raise RuntimeError(f"'{LEADER}' is not connected")
        missing = [n for n in self.config.modules if n not in self.modules]
        if missing:
            log.warning("running without: %s", ", ".join(missing))
        ordered = {n: self.modules[n] for n in self.config.module_names() if n in self.modules}
        self.run = RunController(ordered, run_name, settings,
                                 extra_info={"config_file": str(self.config.path)})
        self.run.start()
        return self.run

    def stop_run(self) -> None:
        if self.run is not None:
            self.run.stop()

    # ---- 終了 --------------------------------------------------------------------

    def close(self, hv_off: bool | None = None) -> None:
        """ランを止め、(設定に従い) HV を下げて接続を閉じる。"""
        if self.run is not None and self.run.is_active():
            self.run.stop()
            self.run.wait(30.0)
        if self.config.hv_off_on_exit if hv_off is None else hv_off:
            try:
                self.hv_off_all()
            except HVError:
                log.exception("HV off failed")
        for module in self.modules.values():
            module.close()
        self.modules.clear()
