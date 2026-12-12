"""Pure swing-pivot detection (hk 8830): strict rule, confirmation, suppression."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.services.retro_v1.pivot_detection import PivotBar, detect_pivots

pytestmark = pytest.mark.unit

T0 = datetime(2026, 1, 2, 0, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)


def bar(
    index: int,
    high: str,
    low: str,
    *,
    complete: bool = True,
    ends_series: bool = False,
    skip: int = 0,
) -> PivotBar:
    start = T0 + (index + skip) * HOUR
    return PivotBar(
        start=start,
        end=start + HOUR,
        high=Decimal(high),
        low=Decimal(low),
        complete=complete,
        ends_series=ends_series,
    )


def follows(a: PivotBar, b: PivotBar) -> bool:
    return a.end == b.start


def series(highs: list[str], lows: list[str] | None = None) -> list[PivotBar]:
    lows = lows or [str(int(h) - 5) for h in highs]
    return [bar(i, h, low) for i, (h, low) in enumerate(zip(highs, lows, strict=True))]


def test_pivot_high_needs_a_strictly_higher_high_than_two_bars_each_side() -> None:
    bars = series(["10", "11", "15", "12", "11", "10"])
    result = detect_pivots(bars, follows=follows)
    assert [(p.kind, p.bar.start, p.price) for p in result.pivots] == [
        ("high", bars[2].start, Decimal("15"))
    ]


def test_confirmed_at_is_the_close_of_the_second_right_bar() -> None:
    bars = series(["10", "11", "15", "12", "11", "10"])
    (pivot,) = [
        p for p in detect_pivots(bars, follows=follows).pivots if p.kind == "high"
    ]
    assert pivot.bar is bars[2]
    assert pivot.confirmed_at == bars[4].end == T0 + 5 * HOUR
    assert pivot.provisional is False


def test_a_tie_with_any_of_the_four_neighbours_is_not_a_pivot() -> None:
    for highs in (
        ["10", "15", "15", "12", "11"],  # equal to the left neighbour
        ["10", "11", "15", "15", "11"],  # equal to the right neighbour
        ["15", "11", "15", "12", "11"],  # equal to the second left bar
        ["10", "11", "15", "12", "15"],  # equal to the second right bar
    ):
        result = detect_pivots(series(highs), follows=follows)
        assert [p for p in result.pivots if p.kind == "high"] == [], highs


def test_pivot_low_is_symmetrical_on_the_lows() -> None:
    bars = series(
        ["30", "30", "30", "30", "30", "30"], ["22", "21", "10", "20", "21", "22"]
    )
    result = detect_pivots(bars, follows=follows)
    lows = [p for p in result.pivots if p.kind == "low"]
    assert [(p.bar.start, p.price, p.confirmed_at) for p in lows] == [
        (bars[2].start, Decimal("10"), bars[4].end)
    ]
    ties = detect_pivots(
        series(["30"] * 5, ["22", "21", "10", "10", "21"]), follows=follows
    )
    assert [p for p in ties.pivots if p.kind == "low"] == []


def test_an_outside_bar_is_both_a_high_and_a_low_pivot() -> None:
    bars = series(["10", "10", "20", "10", "10"], ["8", "8", "1", "8", "8"])
    kinds = sorted(p.kind for p in detect_pivots(bars, follows=follows).pivots)
    assert kinds == ["high", "low"]


def test_fewer_than_two_right_bars_confirms_nothing() -> None:
    result = detect_pivots(series(["10", "11", "15", "12"]), follows=follows)
    assert result.pivots == []


def test_an_incomplete_bar_in_the_window_suppresses_the_pivot_and_is_counted() -> None:
    bars = series(["10", "11", "15", "12", "11", "10"])
    bars[4] = bar(4, "11", "6", complete=False)  # the second right bar
    result = detect_pivots(bars, follows=follows)
    assert [p for p in result.pivots if p.kind == "high"] == []
    assert bars[2] in result.incomplete_centres


def test_an_incomplete_bar_far_from_the_window_does_not_suppress_it() -> None:
    bars = series(["10", "11", "15", "12", "11", "10", "9"])
    bars[6] = bar(6, "9", "4", complete=False)
    result = detect_pivots(bars, follows=follows)
    assert [p.bar for p in result.pivots if p.kind == "high"] == [bars[2]]


def test_a_missing_bar_breaks_the_window_and_is_a_hole() -> None:
    bars = [
        bar(0, "10", "5"),
        bar(1, "11", "6"),
        bar(2, "15", "10"),
        bar(3, "12", "7", skip=1),  # one bucket missing after the centre
        bar(4, "11", "6", skip=1),
        bar(5, "10", "5", skip=1),
    ]
    result = detect_pivots(bars, follows=follows)
    assert [p for p in result.pivots if p.kind == "high"] == []
    assert result.holes_after == [bars[2]]


def test_a_series_boundary_is_not_a_hole_but_still_ends_every_window() -> None:
    bars = [
        bar(0, "10", "5"),
        bar(1, "11", "6"),
        bar(2, "15", "10", ends_series=True),
        bar(3, "12", "7", skip=20),
        bar(4, "11", "6", skip=20),
        bar(5, "10", "5", skip=20),
    ]
    result = detect_pivots(bars, follows=follows)
    assert result.holes_after == []
    assert [p for p in result.pivots if p.kind == "high"] == []


def test_provisional_is_the_highest_high_and_lowest_low_of_the_last_two_bars() -> None:
    bars = series(["10", "11", "15", "12", "13"], ["5", "6", "10", "7", "9"])
    result = detect_pivots(bars, follows=follows, live=True)
    assert [
        (p.kind, p.bar, p.price, p.confirmed_at, p.provisional)
        for p in result.provisional
    ] == [
        ("high", bars[4], Decimal("13"), None, True),
        ("low", bars[3], Decimal("7"), None, True),
    ]
    # only offered while the series can still receive bars
    assert detect_pivots(bars, follows=follows, live=False).provisional == []


def test_provisional_has_no_candidate_on_a_tie_or_an_incomplete_last_bar() -> None:
    tie = series(["10", "11", "15", "13", "13"], ["5", "6", "10", "7", "7"])
    assert detect_pivots(tie, follows=follows, live=True).provisional == []
    bars = series(["10", "11", "15", "12", "13"])
    bars[4] = bar(4, "13", "8", complete=False)
    assert detect_pivots(bars, follows=follows, live=True).provisional == []


def test_confirmed_rows_never_contain_a_provisional_candidate() -> None:
    bars = series(["10", "11", "15", "12", "11", "10", "12"])
    result = detect_pivots(bars, follows=follows, live=True)
    assert all(not p.provisional and p.confirmed_at is not None for p in result.pivots)
    assert all(p.provisional and p.confirmed_at is None for p in result.provisional)
