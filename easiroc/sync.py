"""親機・子機のイベント対応付け (オフライン)。共通クロックは使わない。

使う情報 (readout.py が *.ts.csv に書く):
  nev     … ファームウェアのイベント番号 (12 bit, DAQ 開始で 0)。親機と子機で基本的に同じ値
  mono_ns … PC がそのイベントを受け取った時刻 (同じ PC の単調増加クロック)

方針:
  - 基本は nev で対応を取る。子機の nev = 親機の nev + k (通常 k = 0)
  - 象山データでは 1 万イベントに 1 回ほど、途中で k が 1 ずれた。
    受信時刻が最もよく合うように、イベントごとの k を決める (=ずれの位置を時刻から見つける)
  - 受信時刻の差が許容範囲を超えるイベントは対応なしとする (統計にだけ使うので捨ててよい)

使い方:  python -m easiroc match data/run_parent_0.ts.csv data/run_child_0.ts.csv
"""

from __future__ import annotations

import bisect
import csv
import statistics
from dataclasses import dataclass, field
from pathlib import Path

NEV_MODULO = 4096
SWITCH_COST = 1.0  # k を切り替えるコスト (行って戻ると 2 なので、1 イベントだけの外れ値では切り替わらない)
MIN_TOLERANCE_NS = 1_000_000  # 許容幅の下限 1 ms


@dataclass(frozen=True)
class TimedEvent:
    event: int  # ファイル内の順番 (decoder の eventID と同じ)
    nev: int  # -1 なら STP なし
    t_ns: int  # PC 受信時刻


@dataclass
class MatchResult:
    pairs: list[tuple[int, int]] = field(default_factory=list)  # (親機 event, 子機 event)
    parent_only: list[int] = field(default_factory=list)
    child_only: list[int] = field(default_factory=list)
    slips: list[tuple[int, int, int]] = field(default_factory=list)  # (親機 event, 前の k, 後の k)
    latency_ms: float = 0.0  # 子機の受信時刻 - 親機の受信時刻 (中央値)
    jitter_ms: float = 0.0  # そのばらつき (MAD を標準偏差に換算)
    tolerance_ms: float = 0.0

    def summary(self) -> str:
        n_parent = len(self.pairs) + len(self.parent_only)
        n_child = len(self.pairs) + len(self.child_only)
        rate = 100.0 * len(self.pairs) / n_parent if n_parent else 0.0
        return (f"parent {n_parent}, child {n_child}, matched {len(self.pairs)} ({rate:.2f}% of parent), "
                f"parent-only {len(self.parent_only)}, child-only {len(self.child_only)}, "
                f"nev slips {len(self.slips)}, latency {self.latency_ms:.3f} ms, "
                f"jitter {self.jitter_ms:.3f} ms, tolerance {self.tolerance_ms:.3f} ms")


def read_ts_csv(path: str | Path) -> list[TimedEvent]:
    with open(path, encoding="utf-8") as f:
        rows = csv.DictReader(line for line in f if not line.startswith("#"))
        return [TimedEvent(int(r["event"]), int(r["nev"]), int(r["mono_ns"])) for r in rows]


def unwrap_nev(events: list[TimedEvent]) -> list[int]:
    """12 bit で一周する nev を、通し番号に直す。"""
    result: list[int] = []
    for ev in events:
        if not result:
            result.append(ev.nev)
        else:
            step = (ev.nev - result[-1]) % NEV_MODULO
            result.append(result[-1] + step)
    return result


def match_events(parent: list[TimedEvent], child: list[TimedEvent],
                 tolerance_ms: float | None = None) -> MatchResult:
    if not parent or not child:
        return MatchResult(parent_only=[e.event for e in parent], child_only=[e.event for e in child])
    has_nev = all(e.nev >= 0 for e in parent) and all(e.nev >= 0 for e in child)
    if not has_nev:
        return _match_by_time(parent, child, tolerance_ms)
    return _match_by_nev(parent, child, tolerance_ms)


# ---------------------------------------------------------------------------
# nev + 受信時刻による対応付け
# ---------------------------------------------------------------------------

def _match_by_nev(parent: list[TimedEvent], child: list[TimedEvent],
                  tolerance_ms: float | None) -> MatchResult:
    up, uc = unwrap_nev(parent), unwrap_nev(child)
    child_at = {u: j for j, u in enumerate(uc)}
    latency, jitter = _time_offset(parent, child)
    tol = _tolerance(parent, jitter, tolerance_ms, widen_at_low_rate=True)

    def residual(i: int, k: int) -> float | None:
        """親機 i と、nev が k だけずれた子機イベントの受信時刻の差 (絶対値)。"""
        j = child_at.get(up[i] + k)
        return None if j is None else abs(child[j].t_ns - parent[i].t_ns - latency)

    ks = _choose_offsets(len(parent), residual, _offset_candidates(parent, child, up, uc), tol)

    result = MatchResult(latency_ms=latency / 1e6, jitter_ms=jitter / 1e6, tolerance_ms=tol / 1e6)
    used: set[int] = set()
    for i, p in enumerate(parent):
        k = ks[i]
        if i > 0 and k != ks[i - 1]:
            result.slips.append((p.event, ks[i - 1], k))
        j = child_at.get(up[i] + k)
        r = residual(i, k)
        if j is None or j in used or r > tol or _ambiguous(i, ks, residual):
            result.parent_only.append(p.event)
            continue
        result.pairs.append((p.event, child[j].event))
        used.add(j)
    result.child_only = [c.event for j, c in enumerate(child) if j not in used]
    return result


def _choose_offsets(n: int, residual, candidates: list[int], tol: float) -> list[int]:
    """各親機イベントの k (子機の nev - 親機の nev) を、ファイル全体で最も整合するように選ぶ。

    k の並びのコスト = Σ(各イベントのコスト) + SWITCH_COST × (k が変わった回数)
      受信時刻が許容幅内で合う: 0〜0.5 (よく合うほど小さい)
      子機に該当イベントが無い・時刻が合わない: 1
    を最小にする並びを動的計画法 (Viterbi) で求める。ファイル全体を見て決めるので、
    取りこぼしと nev のずれが近くで重なっても、ずれの位置を取り違えにくい。
    """
    def cost(i: int, k: int) -> float:
        r = residual(i, k)
        if r is None or r > tol:
            return 1.0
        return 0.5 * (r / tol) ** 2

    total = [cost(0, k) for k in candidates]
    back: list[tuple[int, list[bool]]] = []  # (直前の最良の k の位置, 各 k が切り替わったか)
    for i in range(1, n):
        best_prev = min(range(len(candidates)), key=total.__getitem__)
        switch_total = total[best_prev] + SWITCH_COST
        switched = [switch_total < t for t in total]
        total = [min(t, switch_total) + cost(i, k) for t, k in zip(total, candidates)]
        back.append((best_prev, switched))

    state = min(range(len(candidates)), key=total.__getitem__)
    states = [state]
    for best_prev, switched in reversed(back):
        if switched[state]:
            state = best_prev
        states.append(state)
    return [candidates[s] for s in reversed(states)]


def _offset_candidates(parent, child, up, uc) -> list[int]:
    """k の候補: 受信時刻が最も近い子機イベントとの nev の差として 2 回以上現れた値。"""
    times = [c.t_ns for c in child]
    counts: dict[int, int] = {}
    for i, p in enumerate(parent):
        k = uc[_nearest(times, p.t_ns)] - up[i]
        counts[k] = counts.get(k, 0) + 1
    frequent = [k for k, c in counts.items() if c >= 2]
    return sorted(frequent or counts)


def _ambiguous(i: int, ks: list[int], residual) -> bool:
    """ずれの直前・直後で、もう一方の k でも受信時刻がほぼ同じくらい合うイベントは捨てる。"""
    others = {ks[j] for j in range(max(0, i - 2), min(len(ks), i + 2 + 1))}
    others.discard(ks[i])
    r = residual(i, ks[i])
    for other in others:
        r_other = residual(i, other)
        if r_other is not None and r > 0.5 * r_other:
            return True
    return False




def _time_offset(parent: list[TimedEvent], child: list[TimedEvent]) -> tuple[float, float]:
    """子機の受信時刻 - 親機の受信時刻 の (中央値, ばらつき)。最も近いもの同士で測る。"""
    times = [c.t_ns for c in child]
    d = [times[_nearest(times, p.t_ns)] - p.t_ns for p in parent]
    return statistics.median(d), _robust_sigma(d)


def _robust_sigma(values: list[float]) -> float:
    if len(values) < 2:
        return 0.0
    center = statistics.median(values)
    return 1.4826 * statistics.median(abs(v - center) for v in values)


def _tolerance(parent: list[TimedEvent], jitter_ns: float, tolerance_ms: float | None,
               widen_at_low_rate: bool) -> float:
    """受信時刻の差の許容幅: 揺らぎの 6σ と 1 ms の大きい方。

    nev で対応を取るときは、レートが低ければイベント間隔の 5% まで広げる
    (PC が一時的に遅れたイベントも拾うため。nev があるので取り違えない)。
    """
    if tolerance_ms is not None:
        return tolerance_ms * 1e6
    tol = max(6 * jitter_ns, MIN_TOLERANCE_NS)
    if widen_at_low_rate and len(parent) > 1:
        intervals = [b.t_ns - a.t_ns for a, b in zip(parent, parent[1:])]
        tol = max(tol, 0.05 * statistics.median(intervals))
    return tol


def _nearest(sorted_times: list[float], t: float) -> int:
    j = bisect.bisect_left(sorted_times, t)
    if j == 0:
        return 0
    if j == len(sorted_times):
        return j - 1
    return j if sorted_times[j] - t < t - sorted_times[j - 1] else j - 1


def _count_within(sorted_times: list[float], t: float, tol: float) -> int:
    return bisect.bisect_right(sorted_times, t + tol) - bisect.bisect_left(sorted_times, t - tol)


# ---------------------------------------------------------------------------
# nev が無いとき (STP off) の時刻だけによる対応付け
# ---------------------------------------------------------------------------

def _match_by_time(parent: list[TimedEvent], child: list[TimedEvent],
                   tolerance_ms: float | None) -> MatchResult:
    """互いに最も近い (相互最近傍) 親機・子機イベントの組を、許容幅内なら対応とする。

    許容幅内に別のイベントもあって区別できない組は捨てる (取り違えるよりよい)。
    """
    latency, jitter = _time_offset(parent, child)
    tol = _tolerance(parent, jitter, tolerance_ms, widen_at_low_rate=False)
    parent_times = [p.t_ns + latency for p in parent]
    child_times = [c.t_ns for c in child]
    result = MatchResult(latency_ms=latency / 1e6, jitter_ms=jitter / 1e6, tolerance_ms=tol / 1e6)
    used = set()
    for i, p in enumerate(parent):
        j = _nearest(child_times, parent_times[i])
        mutual = _nearest(parent_times, child_times[j]) == i
        unique = (_count_within(child_times, parent_times[i], tol) == 1
                  and _count_within(parent_times, child_times[j], tol) == 1)
        if mutual and unique and abs(child_times[j] - parent_times[i]) <= tol:
            result.pairs.append((p.event, child[j].event))
            used.add(j)
        else:
            result.parent_only.append(p.event)
    result.child_only = [c.event for j, c in enumerate(child) if j not in used]
    return result


def write_pairs(result: MatchResult, path: str | Path) -> None:
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["parent_event", "child_event"])
        writer.writerows(result.pairs)
