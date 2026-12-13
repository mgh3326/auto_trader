"""Detection: close-only engulf with tolerance, channel-v1, candidates and controls (hk 8862)."""

from __future__ import annotations

import pytest

from research.order_block import config as C
from research.order_block.detect import (
    Pivots,
    block_flags,
    channel_v1,
    engulf_sign,
    find_candidates,
)

from .helpers import bars, swing_series

pytestmark = pytest.mark.unit


def test_the_operators_btcusdt_12h_bearish_block_needs_the_close_only_engulf():
    # bull bar O 48,582.58 C 50,433.05, next bar O 50,431.94 C 48,240.18: the strict
    # open test misses by 1.11 USDT, the close-only rule with tolerance accepts it.
    oa, ca, ob, cb = 48582.58, 50433.05, 50431.94, 48240.18
    assert not ob >= ca  # a strict "opens beyond the body" test fails
    assert engulf_sign("BTCUSDT", oa, ca, ob, cb) == -1
    # the box is the first bar's body and the stop its high (checked on the candidate below)


def test_the_mirror_bullish_block_and_what_is_not_a_block():
    assert engulf_sign("BTCUSDT", 50433.05, 48582.58, 48583.69, 51000.0) == 1
    # a gap well beyond the tolerance is not an engulf
    assert engulf_sign("BTCUSDT", 50433.05, 48582.58, 49500.0, 51000.0) == 0
    # the second bar must close beyond the first bar's open
    assert engulf_sign("BTCUSDT", 50433.05, 48582.58, 48583.0, 49000.0) == 0
    # two bars of the same colour are never a block
    assert engulf_sign("BTCUSDT", 100.0, 110.0, 110.0, 120.0) == 0


def test_the_tolerance_is_the_larger_of_two_ticks_and_five_bp():
    # DOGE at 0.01: 2 ticks = 2e-5 beats 0.05% = 5e-6
    assert engulf_sign("DOGEUSDT", 0.0101, 0.0099, 0.0099 + 1.9e-5, 0.0102) == 1
    assert engulf_sign("DOGEUSDT", 0.0101, 0.0099, 0.0099 + 2.5e-5, 0.0102) == 0
    # BTC at 50,000: 0.05% = 25
    assert engulf_sign("BTCUSDT", 50100.0, 50000.0, 50024.0, 50200.0) == 1
    assert engulf_sign("BTCUSDT", 50100.0, 50000.0, 50026.0, 50200.0) == 0


def test_block_flags_need_both_bars_complete():
    s = bars(
        [(10, 11, 9, 10), (10, 10.2, 8, 8.5), (8.4, 12, 8, 11.5), (11.5, 12, 11, 11.8)]
    )
    assert list(block_flags(s)) == [0, 1, 0, 0]
    s.ok[2] = False
    assert list(block_flags(s)) == [0, 0, 0, 0]


def test_channel_v1_a_descending_upper_line_with_a_parallel_lower_line():
    # highs 120@10 and 110@30, lows 100@20 and 90@40: A uses the low between the highs
    ch = channel_v1(
        [(10, True, 120.0), (20, False, 100.0), (30, True, 110.0), (40, False, 90.0)]
    )
    assert ch is not None
    assert ch.upper.at(10) == 120.0 and ch.upper.at(30) == 110.0
    assert ch.lower.at(20) == 100.0 and ch.lower.slope == ch.upper.slope == -0.5
    assert ch.lower.at(30) == 95.0


def test_channel_v1_b_rising_lows_and_the_tie_and_flat_rules():
    # lows 100@10 -> 110@30 rising (B), one high 120@20 between them
    ch = channel_v1([(10, False, 100.0), (20, True, 120.0), (30, False, 110.0)])
    assert ch is not None
    assert ch.lower.at(10) == 100.0 and ch.lower.at(30) == 110.0
    assert (
        ch.upper.at(20) == 120.0
    )  # parallel through the highest high between the lows
    # a later pair of highs (120@20, 125@40) makes A newer than B: A wins
    ch = channel_v1(
        [(10, False, 100.0), (20, True, 120.0), (30, False, 110.0), (40, True, 125.0)]
    )
    assert ch is not None and ch.last == 40 and ch.upper.at(20) == 120.0
    assert (
        ch.lower.at(30) == 110.0
    )  # A's lower line goes through the low between its highs
    # flat highs give no A; flat/falling lows give no B
    assert (
        channel_v1([(10, True, 120.0), (20, False, 100.0), (30, True, 120.0)]) is None
    )
    assert (
        channel_v1([(10, False, 100.0), (20, True, 120.0), (30, False, 99.0)]) is None
    )
    # A and B both exist: the one with the newer latest pivot wins, a tie takes A
    pts = [
        (5, False, 90.0),
        (10, True, 120.0),
        (15, False, 95.0),
        (30, True, 110.0),
        (40, False, 105.0),
    ]
    ch = channel_v1(pts)
    assert (
        ch is not None and ch.last == 40
    )  # B (lows 95@15 -> 105@40) is newer than A (30)


def test_the_box_stop_target_and_control_of_a_bullish_block():
    e, c, skips = find_candidates(swing_series())
    cand = next(x for x in e if x.box_i == 40)
    assert (cand.sign, cand.formed_i) == (1, 41)
    assert (cand.top, cand.mid, cand.bottom, cand.stop) == (102.0, 100.0, 98.0, 95.0)
    assert cand.t1 == 130.0  # the confirmed swing high at bar 20
    assert cand.anchor == "BTCUSDT:1h:1:30"
    assert cand.planned_average == pytest.approx(99.5)
    assert cand.risk == pytest.approx(4.5)
    assert not cand.swept
    # control: the same box translated so that its wick end sits on the swing low 90
    ctl = next(x for x in c if x.box_i == 40)
    assert (ctl.top, ctl.mid, ctl.bottom, ctl.stop) == (97.0, 95.0, 93.0, 90.0)
    assert ctl.risk == pytest.approx(cand.risk)  # same width and wick: same risk
    assert ctl.t1 == cand.t1 and ctl.kind == "C" and ctl.anchor == cand.anchor
    assert skips["blocks"] >= 1


def test_swept_prior_low_needs_a_wick_through_the_swing_and_a_close_back_above():
    plain = next(x for x in find_candidates(swing_series())[0] if x.box_i == 40)
    swept = next(
        x for x in find_candidates(swing_series(box_low=85.0))[0] if x.box_i == 40
    )
    assert not plain.swept and swept.swept
    # the sweep flag travels to the control of that block
    # (a swept box's wick end is below the swing, so its control zone is translated up
    # and is only kept while it stays below the price: close the engulf high enough)
    ctl = next(
        x
        for x in find_candidates(swing_series(box_low=85.0, engulf_close=120.0))[1]
        if x.box_i == 40
    )
    assert ctl.swept and ctl.stop == 90.0 and ctl.top == 107.0
    assert not any(
        x.box_i == 40 for x in find_candidates(swing_series(box_low=85.0))[1]
    )  # engulf close 104: the zone top 107 is above the price, no control


def test_a_bearish_block_is_the_mirror_in_long_space():
    s = swing_series()
    n = len(s)
    mirrored = bars(
        [(400 - s.o[i], 400 - s.lo[i], 400 - s.h[i], 400 - s.c[i]) for i in range(n)]
    )
    e, c, _ = find_candidates(mirrored)
    cand = next(x for x in e if x.box_i == 40)
    assert cand.sign == -1
    # long space = original - 400: the same box, stop and target as the bullish case
    assert (cand.top, cand.mid, cand.bottom, cand.stop) == (
        -298.0,
        -300.0,
        -302.0,
        -305.0,
    )
    assert cand.t1 == -270.0
    assert cand.risk == pytest.approx(4.5)
    assert cand.anchor == "BTCUSDT:1h:-1:30"
    ctl = next(x for x in c if x.box_i == 40)
    assert (ctl.top, ctl.stop) == (-303.0, -310.0)


def test_a_block_whose_life_does_not_fit_the_segment_is_cut_without_reading_an_outcome():
    s = swing_series()
    s.ok[80] = False  # a hole inside the 48-bar life of the block at bars 40/41
    e, c, skips = find_candidates(s)
    assert not any(x.box_i == 40 for x in e)
    assert skips["E/cut"] >= 1


def test_the_target_must_lie_above_the_box_and_the_control_below_the_price():
    s = swing_series()
    # lower the swing high below the box top: no target above the box
    s.h[20] = 101.5
    e, c, skips = find_candidates(s)
    assert not any(x.box_i == 40 for x in e)
    assert skips["E/target_not_above_box"] >= 1


def test_pivots_are_confirmed_two_bars_later_and_strict():
    s = swing_series()
    p = Pivots(s)
    assert p.swing(1, "target", 19, 0) is None  # not confirmed yet at bar 19
    assert p.swing(1, "target", 22, 0)[0] == 20
    assert C.PIVOT_K == 2
