"""MPPC バイアス電圧 (HV) のランプ制御。

一段ずつ電圧を変え、その都度モニタ ADC で電圧と電流を確認する。
電流が上限を超えたまま戻らないときは HV を 0 V にして HVError を送出する。
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass

from .module import EasirocModule

log = logging.getLogger(__name__)


class HVError(RuntimeError):
    pass


@dataclass
class RampSettings:
    step_v: float = 10.0  # 1 段の変化量
    wait_s: float = 1.0  # 1 段ごとの待ち時間
    current_limit_ua: float = 20.0  # 電流の上限
    overshoot_v: float = 5.0  # 設定値をこれ以上超えた読み値はエラー
    checks: int = 3  # 上限超過時に読み直す回数


def ramp_hv(module: EasirocModule, target_v: float, settings: RampSettings,
            abort: threading.Event | None = None) -> float:
    """HV を target_v まで段階的に変える。最終的な読み値 (V) を返す。"""
    start = module.hv_setpoint
    if start is None:  # アプリ起動直後などで設定値が分からないときは読み値から始める
        start, _ = module.read_hv_and_current()
        start = max(0.0, round(start, 1))

    voltage = start
    for step_v in _steps(start, target_v, settings.step_v):
        if abort is not None and abort.is_set():
            raise HVError(f"{module.name}: HV ramp aborted at {module.hv_setpoint} V")
        module.set_hv(step_v)
        time.sleep(settings.wait_s)
        voltage = _check(module, step_v, settings)
        log.info("%s: HV %.1f V -> read %.2f V", module.name, step_v, voltage)
    return voltage


def _steps(start: float, target: float, step: float) -> list[float]:
    """start から target までの中間点 (target を含む)。"""
    if step <= 0:
        return [target]
    points = []
    v = start
    while abs(target - v) > step:
        v += step if target > v else -step
        points.append(round(v, 3))
    points.append(target)
    return points


def _check(module: EasirocModule, setpoint: float, settings: RampSettings) -> float:
    for attempt in range(settings.checks):
        voltage, current = module.read_hv_and_current()
        if voltage <= setpoint + settings.overshoot_v and current <= settings.current_limit_ua:
            return voltage
        log.warning("%s: HV over limit (%.2f V, %.2f uA), retry %d/%d",
                    module.name, voltage, current, attempt + 1, settings.checks)
        time.sleep(1.0)
    emergency_off(module)
    raise HVError(f"{module.name}: HV over limit ({voltage:.2f} V, {current:.2f} uA); set to 0 V")


def emergency_off(module: EasirocModule) -> None:
    """ランプせずに HV を 0 V にする。通信エラーでも例外は投げずログだけ残す。"""
    try:
        module.set_hv(0.0)
        log.warning("%s: HV set to 0 V", module.name)
    except Exception:  # noqa: BLE001  安全側の処理なので何があっても続行する
        log.exception("%s: failed to set HV to 0 V", module.name)
