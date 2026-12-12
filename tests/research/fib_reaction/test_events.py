from __future__ import annotations

import numpy as np
import pytest

from research.fib_reaction import config as C
from research.fib_reaction.events import (
    Entry,
    detect_entry,
    leg_entries,
    leg_events,
    level_of,
    placebo_ratios,
    resolve,
)
from research.fib_reaction.legs import build_legs

from .helpers import series, up_leg_series

pytestmark = pytest.mark.unit

FLAT_TAIL_LEN = C.LEVEL_WINDOW_BARS + C.HORIZON_BARS + 5


def _leg(tail):
    h, lo, c = up_leg_series(tail=tail)
    s = series(h, lo, c)
    legs, _ = build_legs(s)
    # later hand-built bars may form pivots of their own; the leg under test is 20 -> 30
    return s, next(lg for lg in legs if (lg.start_i, lg.end_i) == (20, 30))


def _tail(prefix, filler, total=FLAT_TAIL_LEN):
    """``prefix`` bars then ``filler`` bars up to ``total`` bars after bar 32."""

    return list(prefix) + [filler] * (total - len(prefix))


def test_entry_at_the_band_edge_and_just_outside():
    probe_s, probe = _leg([(127.0, 126.0, 126.5)])
    level = level_of(probe, 0.5)
    edge = level + C.BAND_ATR * probe.atr
    far = (probe.end_price - 1.0, probe.end_price - 2.0, probe.end_price - 1.5)
    # a bar whose low is exactly the band top enters; one tick above does not
    s, leg = _leg(_tail([(edge + 1.0, edge, edge + 0.5)], far))
    j, reason = detect_entry(s, leg, 0.5)
    assert (j, reason) == (33, "entry")
    s, leg = _leg(_tail([(edge + 1.0, edge + 1e-6, edge + 0.5)], far))
    assert detect_entry(s, leg, 0.5) == (None, "no_entry")


def test_the_band_must_be_reached_after_the_leg_is_known():
    s, leg = _leg(_tail([(127.0, 126.0, 126.5)], (127.0, 126.0, 126.5)))
    # ratio 0.05 puts the level inside bars 31/32 that closed before the leg was known
    assert detect_entry(s, leg, 0.05) == (None, "pre_touched")


def test_a_bar_beyond_the_end_pivot_voids_untouched_levels():
    s0, leg0 = _leg(_tail([(127.0, 126.0, 126.5)], (127.0, 126.0, 126.5)))
    level = level_of(leg0, 0.5)
    deep = (level + 1.0, level - 0.2, level + 0.5)
    # extension bar first, band touch later -> voided
    s, leg = _leg(_tail([(131.0, 127.0, 130.0), deep], (127.0, 126.0, 126.5)))
    assert detect_entry(s, leg, 0.5) == (None, "voided")
    # band touch first, extension later -> the entry stands
    s, leg = _leg(_tail([deep, (131.0, 127.0, 130.0)], (127.0, 126.0, 126.5)))
    assert detect_entry(s, leg, 0.5) == (33, "entry")


def test_a_gap_through_the_band_is_not_an_entry():
    s0, leg0 = _leg(_tail([(127.0, 126.0, 126.5)], (127.0, 126.0, 126.5)))
    level = level_of(leg0, 0.5)
    below = level - 2.0
    s, leg = _leg(_tail([(below, below - 1.0, below - 0.5)], (127.0, 126.0, 126.5)))
    assert detect_entry(s, leg, 0.5) == (None, "gap_through")


def test_a_cut_window_is_reported_not_called_no_entry():
    s, leg = _leg([(127.0, 126.0, 126.5)] * 5)
    assert detect_entry(s, leg, 0.5) == (None, "window_cut")


def _entry_series(after, entry_bar_close_offset=0.2):
    """Entry on bar 33 for ratio 0.5, then ``after`` bars, padded flat."""

    s0, leg0 = _leg(_tail([(127.0, 126.0, 126.5)], (127.0, 126.0, 126.5)))
    level = level_of(leg0, 0.5)
    entry_bar = (level + 0.5, level, level + entry_bar_close_offset)
    quiet = (level + 0.4, level - 0.4, level)
    tail = [entry_bar] + list(after)
    tail = tail + [quiet] * (FLAT_TAIL_LEN - len(tail))
    s, leg = _leg(tail)
    return s, leg, level


def test_reaction_break_none_and_ambiguous_on_hand_built_bars():
    s0, leg0 = _leg(_tail([(127.0, 126.0, 126.5)], (127.0, 126.0, 126.5)))
    ra = C.REACT_ATR * leg0.atr
    level = level_of(leg0, 0.5)

    # reaction: a later high reaches level + R x ATR before any close beyond
    s, leg, level = _entry_series([(level + ra + 0.1, level + 0.1, level + 0.5)])
    en = Entry("F", 0.5, level, 33)
    assert resolve(s, leg, en)[0] == "reaction"

    # break: a later bar closes R x ATR below the level first
    s, leg, level = _entry_series([(level + 0.3, level - ra - 0.3, level - ra - 0.1)])
    assert resolve(s, leg, Entry("F", 0.5, level, 33))[0] == "break"

    # none: nothing reaches either threshold within the horizon
    s, leg, level = _entry_series([])
    assert resolve(s, leg, Entry("F", 0.5, level, 33))[0] == "none"

    # ambiguous: one bar both reaches the reaction level and closes beyond the break level
    s, leg, level = _entry_series(
        [(level + ra + 0.5, level - ra - 1.0, level - ra - 0.5)]
    )
    assert resolve(s, leg, Entry("F", 0.5, level, 33))[0] == "ambiguous"


def test_the_entry_bar_counts_only_through_its_close():
    s0, leg0 = _leg(_tail([(127.0, 126.0, 126.5)], (127.0, 126.0, 126.5)))
    ra = C.REACT_ATR * leg0.atr
    level = level_of(leg0, 0.5)
    # the entry bar's HIGH is far above the reaction level but its close is not:
    # the high may have come before the touch, so it is not a reaction
    tall = (level + 3 * ra, level, level + 0.1)
    tail = [tall] + [(level + 0.4, level - 0.4, level)] * (FLAT_TAIL_LEN - 1)
    s, leg = _leg(tail)
    assert resolve(s, leg, Entry("F", 0.5, level, 33))[0] == "none"
    # a close at level + R x ATR on the entry bar is a reaction
    closer = (level + 3 * ra, level, level + ra + 1e-6)
    tail = [closer] + [(level + 0.4, level - 0.4, level)] * (FLAT_TAIL_LEN - 1)
    s, leg = _leg(tail)
    assert resolve(s, leg, Entry("F", 0.5, level, 33))[0] == "reaction"


def test_an_outcome_window_cut_by_the_end_of_the_data_is_dropped():
    s0, leg0 = _leg(_tail([(127.0, 126.0, 126.5)], (127.0, 126.0, 126.5)))
    level = level_of(leg0, 0.5)
    tail = [(level + 0.5, level, level + 0.2)] + [(level + 0.4, level - 0.4, level)] * 3
    s, leg = _leg(tail)
    assert detect_entry(s, leg, 0.5)[0] == 33
    assert resolve(s, leg, Entry("F", 0.5, level, 33)) is None
    rows, skips = leg_events(s, leg)
    assert not any(r["ratio"] == 0.5 for r in rows)


def test_forward_return_is_signed_in_the_reversal_direction_and_in_atr():
    s, leg, level = _entry_series([])
    outcome, fwd = resolve(s, leg, Entry("F", 0.5, level, 33))
    close_h = s.c[33 + C.HORIZON_BARS]
    assert fwd == pytest.approx((close_h - level) / leg.atr)


def test_a_mirrored_series_mirrors_every_decision():
    s, leg, level = _entry_series([])
    ra = C.REACT_ATR * leg.atr
    tail_bar = (level + ra + 0.1, level + 0.1, level + 0.5)
    s, leg, level = _entry_series([tail_bar])
    pivot = 260.0
    mirror = series(pivot - s.lo, pivot - s.h, pivot - s.c)
    legs_m, _ = build_legs(mirror)
    leg_m = next(lg for lg in legs_m if (lg.start_i, lg.end_i) == (20, 30))
    assert leg_m.direction == -1
    rows_up, _ = leg_events(s, leg)
    rows_dn, _ = leg_events(mirror, leg_m)
    order = lambda r: (r["arm"], r["ratio"])  # noqa: E731
    up, dn = sorted(rows_up, key=order), sorted(rows_dn, key=order)
    assert [(r["arm"], r["ratio"], r["outcome"]) for r in up] == [
        (r["arm"], r["ratio"], r["outcome"]) for r in dn
    ]
    for a, b in zip(up, dn, strict=True):
        assert a["fwd_atr"] == pytest.approx(b["fwd_atr"])


def test_placebo_ratios_depend_only_on_the_leg_and_stay_in_range():
    a = placebo_ratios("BTCUSDT:1h:1:2")
    assert a == placebo_ratios("BTCUSDT:1h:1:2")
    assert a != placebo_ratios("BTCUSDT:1h:1:3")
    assert len(a) == C.PLACEBO_N
    assert all(C.PLACEBO_LOW <= r <= C.PLACEBO_HIGH for r in a)


def test_control_ratios_are_five_non_fibonacci_values_interleaved_with_the_fib_set():
    assert len(C.FIB) == len(C.CONTROL) == 5
    assert not set(C.FIB) & set(C.CONTROL)
    merged = sorted([(r, "F") for r in C.FIB] + [(r, "C") for r in C.CONTROL])
    assert [a for _, a in merged] == ["C", "F", "C", "F", "C", "F", "C", "F", "C", "F"]


def _random_walk(seed=7, n=900):
    rng = np.random.default_rng(seed)
    steps = rng.normal(0, 1.0, n)
    c = 1000.0 + np.cumsum(steps)
    spread = rng.uniform(0.2, 1.2, n)
    h = c + spread
    lo = c - spread
    return h, lo, c


def test_legs_never_depend_on_bars_after_their_confirmation():
    h, lo, c = _random_walk()
    full, _ = build_legs(series(h, lo, c))
    assert len(full) > 10
    for m in range(60, len(h) - 1, 37):
        part, _ = build_legs(series(h[: m + 1], lo[: m + 1], c[: m + 1]))
        expected = [lg for lg in full if lg.conf_i <= m]
        got = list(part)
        key = lambda lg: (lg.start_i, lg.end_i, lg.conf_i, lg.direction, lg.atr)  # noqa: E731
        assert [key(lg) for lg in got] == [key(lg) for lg in expected], m


def test_no_event_uses_a_bar_at_or_before_the_confirmation_bar():
    h, lo, c = _random_walk(seed=11)
    s = series(h, lo, c)
    legs, _ = build_legs(s)
    n_entries = 0
    for leg in legs:
        entries, _ = leg_entries(s, leg)
        for en in entries:
            n_entries += 1
            assert en.index >= leg.conf_i + 1
            assert en.index <= leg.conf_i + C.LEVEL_WINDOW_BARS
    assert n_entries > 20


def test_an_outcome_does_not_depend_on_bars_after_its_horizon():
    h, lo, c = _random_walk(seed=5)
    s = series(h, lo, c)
    legs, _ = build_legs(s)
    rng = np.random.default_rng(0)
    checked = 0
    for leg in legs:
        entries, _ = leg_entries(s, leg)
        for en in entries:
            base = resolve(s, leg, en)
            if base is None:
                continue
            cut = en.index + C.HORIZON_BARS + 1
            h2, lo2, c2 = h.copy(), lo.copy(), c.copy()
            noise = rng.normal(0, 50.0, len(h) - cut)
            h2[cut:] += 100.0 + np.abs(noise)
            lo2[cut:] -= 100.0 + np.abs(noise)
            s2 = series(h2, lo2, c2)
            assert resolve(s2, leg, en) == base
            checked += 1
    assert checked > 20
