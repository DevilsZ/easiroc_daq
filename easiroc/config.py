"""DAQ 全体の設定ファイル (daq_config.yml) の読み込み。

EASIROC のレジスタ設定は従来どおり yaml_parent/ yaml_child/ yaml_common/ に置き、
このファイルには「どのモジュールに繋ぐか」「何を読み出すか」「HV」「ラン」の設定だけを書く。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .hv import RampSettings
from .module import EasirocModule, ReadoutOptions

LEADER = "parent"  # 自分でトリガーを作るモジュールの名前 (子機はこのトリガーで動く)


@dataclass
class ModuleConfig:
    host: str
    register_dir: Path
    tcp_port: int = 24
    udp_port: int = 4660
    hv_v: float = 0.0  # 測定時の HV 設定値


@dataclass
class RunDefaults:
    output_dir: Path = Path("data")
    events_per_file: int = 1000
    n_files: int = 0  # 0 = 停止するまで続ける
    child_drain_s: float = 1.0  # 親機を止めたあと子機の残りデータを待つ時間
    max_consecutive_errors: int = 3
    record_monitor: bool = True  # ファイルの切り替えごとに HV・電流・温度を記録する


@dataclass
class DaqConfig:
    modules: dict[str, ModuleConfig]
    common_dir: Path
    readout: ReadoutOptions = field(default_factory=ReadoutOptions)
    stp_mode: int = 0
    run: RunDefaults = field(default_factory=RunDefaults)
    ramp: RampSettings = field(default_factory=RampSettings)
    hv_off_on_exit: bool = True  # 終了時・致命的エラー時に HV を 0 V にする
    path: Path | None = None

    def module_names(self) -> list[str]:
        """子機が先、親機が最後の順。"""
        return sorted(self.modules, key=lambda n: n == LEADER)

    def create_module(self, name: str) -> EasirocModule:
        """設定どおりに EasirocModule を作る (YAML を読むだけで、まだ通信はしない)。"""
        m = self.modules[name]
        return EasirocModule(
            name=name, host=m.host, register_dir=m.register_dir, common_dir=self.common_dir,
            tcp_port=m.tcp_port, udp_port=m.udp_port, readout=self.readout, stp_mode=self.stp_mode,
        )


def load_config(path: str | Path) -> DaqConfig:
    path = Path(path).resolve()
    base = path.parent
    with open(path, encoding="utf-8") as f:
        raw = yaml.safe_load(f)

    modules = {}
    for name, m in raw["modules"].items():
        modules[name] = ModuleConfig(
            host=m["host"],
            register_dir=base / m["register_dir"],
            tcp_port=int(m.get("tcp_port", 24)),
            udp_port=int(m.get("udp_port", 4660)),
            hv_v=float(m.get("hv_v", 0.0)),
        )
    if LEADER not in modules:
        raise ValueError(f"{path}: module '{LEADER}' is required")

    run_raw = raw.get("run", {})
    run = RunDefaults(
        output_dir=base / run_raw.get("output_dir", "data"),
        events_per_file=int(run_raw.get("events_per_file", 1000)),
        n_files=int(run_raw.get("n_files", 0)),
        child_drain_s=float(run_raw.get("child_drain_s", 1.0)),
        max_consecutive_errors=int(run_raw.get("max_consecutive_errors", 3)),
        record_monitor=bool(run_raw.get("record_monitor", True)),
    )
    hv_raw = raw.get("hv", {})
    ramp = RampSettings(
        step_v=float(hv_raw.get("ramp_step_v", 10.0)),
        wait_s=float(hv_raw.get("ramp_wait_s", 1.0)),
        current_limit_ua=float(hv_raw.get("current_limit_ua", 20.0)),
        overshoot_v=float(hv_raw.get("overshoot_v", 5.0)),
    )
    ro = raw.get("readout", {})
    return DaqConfig(
        modules=modules,
        common_dir=base / raw.get("common_dir", "yaml_common"),
        readout=ReadoutOptions(adc=bool(ro.get("adc", True)), tdc=bool(ro.get("tdc", False)),
                               scaler=bool(ro.get("scaler", True)), stp=bool(ro.get("stp", True))),
        stp_mode=int(ro.get("stp_mode", 0)),
        run=run,
        ramp=ramp,
        hv_off_on_exit=bool(hv_raw.get("off_on_exit", True)),
        path=path,
    )
