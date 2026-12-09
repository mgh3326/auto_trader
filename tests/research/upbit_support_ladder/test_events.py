from __future__ import annotations

import numpy as np
import pytest

from research.upbit_support_ladder import config as C
from research.upbit_support_ladder.events import (
    Event,
    Support,
    cluster_events,
    detect,
    find_supports,
    in_window,
    swing_low_mask,
)

from .helpers import T0, series_panel

pytestmark = pytest.mark.unit


_series_panel = series_panel


def _quiet(n: int, level: float = 1000.0, noise: float = 0.0, seed: int = 0):
    rng = np.random.default_rng(seed)
    return list(level + rng.normal(0, noise, n))


def test_swing_low_mask_needs_k_bars_on_each_side():
    low = np.array([5.0] * 10 + [3.0] + [5.0] * 10)
    mask = swing_low_mask(low, k=3)
    assert mask[10] and mask.sum() == 1
    # a low in the last k slots is not yet confirmed (no right-hand window)
    low2 = np.array([5.0] * 10 + [3.0, 5.0])
    assert not swing_low_mask(low2, k=3).any()


def _with_support(closes: list[float]) -> list[float]:
    closes = list(closes)
    closes[500] = 800.0  # an unbroken swing low far below the later decline
    return closes


def test_a_decline_is_one_event_not_one_per_day():
    base = _quiet(900, noise=1.0) + [1000 - 6 * i for i in range(1, 30)] + [840.0] * 400
    events, skips = detect(_series_panel(_with_support(base)))
    triggers = [e.slot for e in events] + [s.slot for s in skips]
    assert (
        len(triggers) == 1
    )  # the decline stays deep: armed again only after depth < D_REARM
    assert triggers[0] >= 900


def test_the_coin_is_armed_again_after_the_depth_recovers_and_the_lockout_ends():
    down = [1000 - 6 * i for i in range(1, 30)] + [840.0] * 250
    up = [840 + 6 * i for i in range(1, 31)] + [1020.0] * 250
    again = [1020 - 6 * i for i in range(1, 30)] + [850.0] * 150
    closes = _with_support(_quiet(900, noise=1.0) + down + up + again)
    events, skips = detect(_series_panel(closes))
    slots = sorted([e.slot for e in events] + [s.slot for s in skips])
    assert len(slots) == 2 and slots[1] - slots[0] >= C.LOCKOUT


def test_detection_is_causal_a_later_change_never_alters_an_earlier_event():
    base = _quiet(900, noise=1.0) + [1000 - 6 * i for i in range(1, 30)] + [840.0] * 200
    a, _ = detect(_series_panel(base))
    changed = list(base)
    for i in range(1000, len(changed)):
        changed[i] += 90.0
    b, _ = detect(_series_panel(changed))
    assert [(e.slot, e.regime, e.limits) for e in a if e.slot < 1000] == [
        (e.slot, e.regime, e.limits) for e in b if e.slot < 1000
    ]


def test_events_without_a_support_below_are_skipped_not_forced():
    # a straight decline: every old low is above the price, nothing below
    closes = [2000 - 0.5 * i for i in range(1100)]
    closes[-120:] = [closes[-121] - 8 * i for i in range(1, 121)]
    events, skips = detect(_series_panel(closes))
    assert not events
    assert any(s.reason == "no_support" for s in skips)


def test_find_supports_prefers_nearest_unbroken_and_separates_levels():
    closes = _quiet(1000, level=1000.0, noise=0.0)
    # swing lows at 960 (slot 600) and 930 (slot 700), then price drifts to 1000
    for s, v in ((600, 960.0), (700, 930.0)):
        closes[s] = v
    panel = _series_panel(closes)
    ab = 2.0
    swing = swing_low_mask(panel.s_low)
    supports = find_supports(panel, 990, ab, swing)
    levels = [s.level for s in supports]
    assert levels == sorted(levels, reverse=True)
    assert len(supports) <= C.N_MAX
    assert all(
        a.level - b.level >= C.SEP * C.TOL * ab
        for a, b in zip(supports, supports[1:], strict=False)
    )
    assert all(s.level + 2 * C.TOL * ab <= panel.s_close[990] for s in supports)


def test_a_broken_swing_low_is_not_a_support():
    closes = _quiet(1000, level=1000.0)
    closes[600] = 960.0
    closes[800] = 900.0  # later low pierces the 960 level deeper than the band
    panel = _series_panel(closes)
    swing = swing_low_mask(panel.s_low)
    supports = find_supports(panel, 990, 2.0, swing)
    assert 959.5 not in [round(s.level, 1) for s in supports]


def _ev(market: str, minute_offset_min: int, regime: str = "drop") -> Event:
    t = T0 + minute_offset_min * 60
    s = Support("swing_low", 900.0, 1)
    return Event(market, 0, t, regime, 1000.0, 1.0, 30.0, 2.0, (s,), (902.0,), 896.0)


def test_events_of_co_moving_coins_are_one_cluster():
    events = [
        _ev("KRW-BTC", 0),
        _ev("KRW-ETH", 30),
        _ev("KRW-SOL", 200),
        _ev("KRW-XRP", 700, "range"),  # still inside BTC's 24 h window
        _ev("KRW-LINK", 1500),  # past the anchor window (the window never extends)
    ]
    clusters = cluster_events(events)
    assert len(clusters) == 2
    assert [m.market for m in clusters[0].members] == [
        "KRW-BTC",
        "KRW-ETH",
        "KRW-SOL",
        "KRW-XRP",
    ]
    assert clusters[0].regime == "drop"  # the earliest member decides
    assert clusters[1].markets == ("KRW-LINK",)


def test_a_cluster_window_is_measured_from_its_anchor_not_chained():
    events = [_ev("KRW-BTC", 0), _ev("KRW-ETH", 1000), _ev("KRW-SOL", 1900)]
    clusters = cluster_events(events)
    # SOL is within 24 h of ETH but not of the BTC anchor: a new cluster, not a chain
    assert [c.markets for c in clusters] == [("KRW-BTC", "KRW-ETH"), ("KRW-SOL",)]


def test_two_events_exactly_24h_apart_are_two_clusters():
    events = [_ev("KRW-BTC", 0), _ev("KRW-ETH", 1440)]
    assert len(cluster_events(events)) == 2


def test_same_time_events_are_ordered_btc_first():
    events = [_ev("KRW-LINK", 0), _ev("KRW-BTC", 0)]
    assert [m.market for m in cluster_events(events)[0].members] == [
        "KRW-BTC",
        "KRW-LINK",
    ]


def test_in_window_uses_the_decision_time_half_open():
    events = [_ev("KRW-BTC", 0), _ev("KRW-ETH", 60)]
    lo, hi = T0, T0 + 60 * 60
    assert [e.market for e in in_window(events, lo, hi)] == ["KRW-BTC"]
