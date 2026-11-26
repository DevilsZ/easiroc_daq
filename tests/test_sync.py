"""nev + PC 受信時刻による対応付けの確認 (乱数で作った疑似データ)。"""

import random

import pytest

from easiroc.sync import TimedEvent, match_events


def simulate(rate_hz, n, jitter_ms, drop=0.0, extra=0.0, start_offset=0, seed=1):
    """親機 n イベント分のトリガーを作り、子機の取りこぼし・nev のずれを入れる。

    戻り値: parent, child, truth (正しい (親機 event, 子機 event) の組)
    """
    rng = random.Random(seed)
    t = 0.0
    parent, child, truth = [], [], []
    child_nev = start_offset
    for i in range(n):
        t += rng.expovariate(rate_hz)
        t_ns = int(t * 1e9)
        parent.append(TimedEvent(i, i % 4096, t_ns + int(rng.gauss(0, jitter_ms) * 1e6)))
        r = rng.random()
        if r < drop:
            child_nev += 1
            continue
        if r < drop + extra:
            child_nev += 1
        child_t = t_ns + 300_000 + int(rng.gauss(0, jitter_ms) * 1e6)  # 子機は 0.3 ms 遅れて届く
        truth.append((i, len(child)))
        child.append(TimedEvent(len(child), child_nev % 4096, child_t))
        child_nev += 1
    return parent, child, truth


@pytest.mark.parametrize("rate_hz", [0.01, 0.5, 5.0, 50.0])
def test_match_with_slips(rate_hz):
    parent, child, truth = simulate(rate_hz, 20000, jitter_ms=1.0, drop=0.0005, extra=0.0005)
    result = match_events(parent, child)
    pairs = set(result.pairs)
    wrong = pairs - set(truth)
    assert not wrong, f"{len(wrong)} wrong pairs"
    assert len(pairs) / len(truth) > 0.995, result.summary()


def test_offset_at_start_is_found():
    # 子機が親機より先にトリガーを 2 つ数えていた場合 (DAQ 開始のずれ)
    parent, child, truth = simulate(5.0, 3000, jitter_ms=1.0, start_offset=2)
    result = match_events(parent, child)
    assert set(result.pairs) == set(truth)


def test_wraparound_of_nev():
    parent, child, truth = simulate(5.0, 10000, jitter_ms=0.5)  # 4096 を 2 回またぐ
    result = match_events(parent, child)
    assert set(result.pairs) == set(truth)


def test_without_nev_uses_time_only():
    parent, child, truth = simulate(0.5, 2000, jitter_ms=1.0, drop=0.01)
    parent = [TimedEvent(e.event, -1, e.t_ns) for e in parent]
    child = [TimedEvent(e.event, -1, e.t_ns) for e in child]
    result = match_events(parent, child)
    # nev が無いと、ほぼ同時に来た 2 イベントは区別できないので捨てる。取り違えは 0 であること
    assert not set(result.pairs) - set(truth)
    assert len(result.pairs) > 0.99 * len(truth)


@pytest.mark.parametrize("rate_hz,jitter_ms", [(100.0, 0.02), (50.0, 1.0), (20.0, 3.0), (5.0, 1.0)])
def test_frequent_faults_never_mismatch(rate_hz, jitter_ms):
    # 実データ (1 万イベントに 1 回) の 100 倍以上の頻度で取りこぼし・nev ずれを起こしても取り違えない
    for seed in range(10):
        parent, child, truth = simulate(rate_hz, 3000, jitter_ms, drop=0.01, extra=0.005, seed=seed)
        result = match_events(parent, child)
        assert not set(result.pairs) - set(truth), f"seed {seed}: {result.summary()}"
        assert len(result.pairs) > 0.99 * len(truth), f"seed {seed}: {result.summary()}"
