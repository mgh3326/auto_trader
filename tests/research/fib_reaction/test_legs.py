from __future__ import annotations

import numpy as np
import pytest

from research.fib_reaction import config as C
from research.fib_reaction.legs import build_legs, pivot_flags, wilder_atr

from .helpers import series, up_leg_series

pytestmark = pytest.mark.unit


def test_pivot_is_strict_and_confirmed_two_bars_later():
    h = np.array([1, 2, 5, 3, 2, 2, 1.0])
    lo = h - 0.5
    ph, _ = pivot_flags(h, lo)
    assert list(np.flatnonzero(ph)) == [2]
    # a tie on a neighbour is not a pivot
    h2 = np.array([1, 2, 5, 5, 2, 2, 1.0])
    ph2, _ = pivot_flags(h2, h2 - 0.5)
    assert not ph2.any()
    # the first/last two bars never carry a pivot
    assert not ph[:2].any() and not ph[-2:].any()


def test_leg_is_known_at_the_close_of_the_second_right_bar():
    h, lo, c = up_leg_series()
    s = series(h, lo, c)
    legs, counts = build_legs(s)
    assert len(legs) == 1, counts
    leg = legs[0]
    assert (leg.start_i, leg.end_i, leg.direction) == (20, 30, 1)
    assert leg.conf_i == 32  # end pivot index + K
    assert leg.conf_end_t == s.end(32)  # the leg exists from the close of bar 32
    assert leg.start_price == 100.0 and leg.end_price == 130.0


def test_leg_size_filter_drops_minor_wiggles():
    n = 33
    h = np.full(n, 105.0)
    lo = np.full(n, 104.0)
    c = np.full(n, 104.5)
    h[20], lo[20], c[20] = 101.0, 100.0, 100.5  # pivot low
    for i in range(21, 30):  # a gentle drift up, highs stay below 102.9
        h[i], lo[i], c[i] = (
            101.0 + 0.2 * (i - 20),
            100.2 + 0.2 * (i - 20),
            100.8 + 0.2 * (i - 20),
        )
    h[30], lo[30], c[30] = 103.0, 102.0, 102.5  # pivot high, only 3 above the low
    h[31], lo[31], c[31] = 102.0, 101.0, 101.5
    h[32], lo[32], c[32] = 101.5, 100.5, 101.0
    legs, counts = build_legs(series(h, lo, c))
    assert legs == []
    assert counts["legs_too_small"] >= 1


def test_leg_exactly_at_the_filter_is_kept_and_just_below_is_not():
    h, lo, c = up_leg_series()
    s = series(h, lo, c)
    legs, _ = build_legs(s)
    atr = legs[0].atr
    size = legs[0].size
    assert size >= C.LEG_MIN_ATR * atr
    # same bars, but demand a slightly larger N than the leg has -> dropped
    original = C.LEG_MIN_ATR
    try:
        C.LEG_MIN_ATR = size / atr + 0.01
        assert build_legs(s)[0] == []
        C.LEG_MIN_ATR = size / atr - 0.01
        assert len(build_legs(s)[0]) == 1
    finally:
        C.LEG_MIN_ATR = original


def test_wilder_atr_starts_after_period_true_ranges():
    h = np.full(30, 101.0)
    lo = np.full(30, 100.0)
    c = np.full(30, 100.5)
    atr = wilder_atr(h, lo, c)
    assert np.isnan(atr[: C.ATR_PERIOD]).all()
    assert atr[C.ATR_PERIOD] == pytest.approx(1.0)
    assert atr[-1] == pytest.approx(1.0)


def test_an_incomplete_bar_cuts_the_series_into_segments():
    h, lo, c = up_leg_series()
    ok = np.ones(len(h), dtype=bool)
    ok[26] = False  # a missing bar inside the up move
    s = series(h, lo, c, ok=ok)
    assert s.segments() == [(0, 26), (27, 33)]
    # nothing is built across the cut: the pivot low 20 and high 30 sit in
    # different segments, so there is no leg
    legs, _ = build_legs(s)
    assert legs == []


def test_extension_reissues_the_leg_from_the_same_start():
    h, lo, c = up_leg_series()
    h, lo, c = list(h), list(lo), list(c)
    # after the first high pivot (30) price dips a little then makes a higher
    # high pivot at 36 without any intervening pivot low
    extra = [
        (128.0, 127.0, 127.5),  # 33
        (128.5, 127.5, 128.0),  # 34
        (131.0, 128.5, 130.8),  # 35
        (140.0, 130.5, 139.5),  # 36  new higher high -> pivot once 37,38 are lower
        (139.0, 135.0, 136.0),  # 37
        (138.0, 134.0, 135.0),  # 38
    ]
    for hh, ll, cc in extra:
        h.append(hh)
        lo.append(ll)
        c.append(cc)
    s = series(h, lo, c)
    legs, counts = build_legs(s)
    ends = [(lg.start_i, lg.end_i) for lg in legs]
    assert (20, 30) in ends and (20, 36) in ends
    assert counts["extensions"] == 1
    first = next(lg for lg in legs if lg.end_i == 30)
    second = next(lg for lg in legs if lg.end_i == 36)
    assert second.conf_i > first.conf_i  # the extension is a later, separate leg
