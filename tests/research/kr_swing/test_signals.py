from __future__ import annotations

import numpy as np
import pytest

from research.kr_swing.signals import build_groups, compute_features
from tests.research.kr_swing.helpers import calendar, listing_rows, panel_of

pytestmark = pytest.mark.unit

N = 300
DAYS = calendar(N)
BIG = 100_000_000.0  # volume that clears the 3e9 floor at a price near 100


def _flat_then_jump(jump_close: float, jump_at: int = 250):
    close = [100.0] * N
    close[jump_at] = jump_close
    return close


def test_breakout_needs_close_strictly_above_prior_200_highest_high():
    for jump, expected in ((101.0, True), (100.0, False), (99.0, False)):
        close = _flat_then_jump(jump)
        high = list(close)
        panel = panel_of(listing_rows("AAA", DAYS, close=close, high=high))
        feats = compute_features(panel)
        assert bool(feats.breakout[0, 250]) is expected
        assert not feats.breakout[0, 249]


def test_breakout_high_of_the_signal_session_itself_is_excluded():
    close = _flat_then_jump(101.0)
    high = list(close)
    high[250] = 500.0  # today's high must not raise the bar to beat
    feats = compute_features(
        panel_of(listing_rows("AAA", DAYS, close=close, high=high))
    )
    assert feats.breakout[0, 250]


def test_breakout_needs_enough_known_prior_highs():
    close = _flat_then_jump(101.0)
    state = ["valid"] * N
    for k in range(60, 100):  # 40 unknown sessions in the prior 200 -> 160 known
        state[k] = "invalid_ohlc"
    feats = compute_features(
        panel_of(listing_rows("AAA", DAYS, close=close, state=state))
    )
    assert not feats.breakout[0, 250]
    assert feats.prior_high_known[0, 250] == 160


def test_alignment_true_for_a_steady_uptrend_false_for_a_downtrend():
    up = [50.0 + 0.5 * k for k in range(N)]
    down = [200.0 - 0.5 * k for k in range(N)]
    panel = panel_of(
        listing_rows("UP", DAYS, close=up), listing_rows("DN", DAYS, close=down)
    )
    feats = compute_features(panel)
    i_up, i_dn = panel.symbols.index("UP"), panel.symbols.index("DN")
    assert feats.aligned[i_up, 200]
    assert not feats.aligned[i_dn, 200]


def test_alignment_unknown_when_too_few_closes():
    up = [50.0 + 0.5 * k for k in range(N)]
    feats = compute_features(panel_of(listing_rows("UP", DAYS, close=up)))
    assert not feats.aligned[0, 50]  # fewer than 90% of 120 closes exist


def test_traded_value_floor_uses_close_times_volume_median():
    big = panel_of(listing_rows("BIG", DAYS, close=100.0, volume=BIG))
    small = panel_of(listing_rows("SML", DAYS, close=100.0, volume=1_000.0))
    assert compute_features(big).floor[0, 100]
    assert not compute_features(small).floor[0, 100]


def test_traded_value_tolerates_two_unknown_sessions_not_three():
    base = ["valid"] * N
    for k in (80, 85):
        base[k] = "invalid_ohlc"
    ok = compute_features(
        panel_of(listing_rows("A", DAYS, close=100.0, volume=BIG, state=base))
    )
    assert ok.floor[0, 90]
    for k in (80, 85, 88):
        base[k] = "invalid_ohlc"
    bad = compute_features(
        panel_of(listing_rows("A", DAYS, close=100.0, volume=BIG, state=base))
    )
    assert not bad.floor[0, 90]


def test_a_no_trade_session_counts_as_zero_traded_value():
    state = ["valid"] * N
    for k in range(70, 90):
        state[k] = "no_trade"
    feats = compute_features(
        panel_of(listing_rows("A", DAYS, close=100.0, volume=BIG, state=state))
    )
    assert not feats.floor[0, 89]  # median of 20 zeros


def test_features_at_j_ignore_every_later_bar():
    rng = np.random.default_rng(7)
    close = list(100 + np.cumsum(rng.normal(0.2, 1.0, N)))
    high = [c + 1 for c in close]
    base = compute_features(
        panel_of(listing_rows("A", DAYS, close=close, high=high, volume=BIG))
    )
    j = 240
    mutated_close = list(close)
    mutated_high = list(high)
    for k in range(j + 1, N):
        mutated_close[k] = close[k] * 3
        mutated_high[k] = high[k] * 3
    after = compute_features(
        panel_of(
            listing_rows("A", DAYS, close=mutated_close, high=mutated_high, volume=BIG)
        )
    )
    for name in ("breakout", "aligned", "floor", "valid"):
        np.testing.assert_array_equal(
            getattr(base, name)[:, : j + 1], getattr(after, name)[:, : j + 1]
        )
    for name in ("ret60", "tv20", "prior_high_known"):
        np.testing.assert_allclose(
            getattr(base, name)[:, : j + 1],
            getattr(after, name)[:, : j + 1],
            equal_nan=True,
        )


def _universe():
    """Four rising listings; the first two break out together at session 250."""
    listings = []
    for n, name in enumerate(("L0", "L1", "L2", "L3")):
        close = [100.0 + 0.1 * n * k / 10 for k in range(N)]
        if name in ("L0", "L1"):
            close[250] = close[249] * 1.5
        high = list(close)
        listings.append(
            listing_rows(name, DAYS, close=close, high=high, volume=BIG * (n + 1))
        )
    return panel_of(*listings)


def test_group_c_has_as_many_names_per_date_as_group_a():
    panel = _universe()
    feats = compute_features(panel)
    groups, meta = build_groups(feats, 0, N - 1)
    a_per_date = np.bincount(groups["A"][:, 1], minlength=N)
    c_per_date = np.bincount(groups["C"][:, 1], minlength=N)
    np.testing.assert_array_equal(a_per_date, c_per_date)
    assert a_per_date.sum() > 0
    assert meta["c_shortfall"] == 0


def test_group_c_reports_a_shortfall_when_names_lack_relative_strength():
    feats = compute_features(_universe())
    # Sessions 30..40 pass the floor but have no 60-session return yet: C has
    # nothing to choose from, and the gap is counted, not silently dropped.
    forced = feats.__class__(
        valid=feats.valid,
        breakout=np.ones_like(feats.breakout),
        aligned=np.ones_like(feats.aligned),
        floor=feats.floor,
        ret60=feats.ret60,
        tv20=feats.tv20,
        prior_high_known=feats.prior_high_known,
    )
    groups, meta = build_groups(forced, 30, 40)
    assert len(groups["A"]) > 0
    assert len(groups["C"]) == 0
    assert meta["c_shortfall"] == len(groups["A"])


def test_groups_nest_a_inside_b_floor_inside_b():
    feats = compute_features(_universe())
    groups, _ = build_groups(feats, 0, N - 1)
    a = {tuple(p) for p in groups["A"]}
    bf = {tuple(p) for p in groups["B_floor"]}
    b = {tuple(p) for p in groups["B"]}
    assert a <= bf <= b


def test_b_and_b_floor_use_exactly_the_dates_on_which_a_has_a_signal():
    # RISE trends up for 230 sessions, then stays flat: A signals stop there.
    close = [100.0 + 0.1 * min(k, 230) for k in range(N)]
    plain = [100.0] * N
    plain[280] = 160.0  # breakout of a thin name: B only, never A
    panel = panel_of(
        listing_rows("RISE", DAYS, close=close, volume=BIG),
        listing_rows("JUMP", DAYS, close=plain, volume=1_000.0),
    )
    feats = compute_features(panel)
    groups, _ = build_groups(feats, 0, N - 1)
    a_dates = set(groups["A"][:, 1].tolist())
    assert a_dates
    for name in ("B", "B_floor"):
        assert set(groups[name][:, 1].tolist()) <= a_dates
    # the unrestricted breakout set does reach other dates
    assert set(np.nonzero(feats.breakout.any(axis=0))[0].tolist()) - a_dates
