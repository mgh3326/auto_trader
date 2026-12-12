"""Confirmed swing highs/lows of one bar series (hk 8830, pure, no I/O).

Rule v1 is fixed: ``LEFT = RIGHT = 2``. A pivot high is the bar whose high is
strictly greater than the highs of the two bars before and the two bars after
it; a pivot low is symmetrical on the lows. A tie is not a pivot. The pivot is
only *known* once its second right bar has closed, so ``confirmed_at`` is the
end of that bar.

A window of five bars counts only when every bar is complete and each bar
starts where the previous one ended. A hole, an incomplete bar, or a series
boundary (a session segment end, a day without a stored bar) therefore never
joins two sides: no pivot is produced from such a window, and the caller is told
how many windows were suppressed so it can state the unknown.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Final, Literal

LEFT: Final = 2
RIGHT: Final = 2

Kind = Literal["high", "low"]


@dataclass(frozen=True, slots=True)
class PivotBar:
    """One closed bar. ``high``/``low`` are ``None`` only on an incomplete bar."""

    start: datetime
    end: datetime
    high: Decimal | None
    low: Decimal | None
    #: ``False`` when the bar's evidence is partial (missing minutes that were
    #: not proven empty, or a daily row without a full OHLC).
    complete: bool
    #: ``True`` when the bar ends its series for good (the end of a session
    #: segment): a bar missing after it is a boundary, not a hole.
    ends_series: bool = False


@dataclass(frozen=True, slots=True)
class Pivot:
    kind: Kind
    bar: PivotBar
    #: ``None`` for a provisional candidate.
    confirmed_at: datetime | None
    provisional: bool

    @property
    def price(self) -> Decimal:
        price = self.bar.high if self.kind == "high" else self.bar.low
        assert price is not None
        return price


@dataclass(slots=True)
class Detection:
    pivots: list[Pivot] = field(default_factory=list)
    provisional: list[Pivot] = field(default_factory=list)
    #: Centres whose five-bar window was contiguous but held an incomplete bar.
    incomplete_centres: list[PivotBar] = field(default_factory=list)
    #: Bars after which the next bar is missing inside the series (a hole).
    holes_after: list[PivotBar] = field(default_factory=list)


def _usable(bar: PivotBar) -> bool:
    return bar.complete and bar.high is not None and bar.low is not None


def detect_pivots(
    bars: Sequence[PivotBar],
    *,
    follows: Callable[[PivotBar, PivotBar], bool],
    live: bool = False,
) -> Detection:
    """Confirmed pivots of ``bars`` (one series, ordered by ``start``).

    ``follows(a, b)`` says ``b`` is the bar right after ``a``. ``live`` says the
    series can still receive bars; only then is a provisional candidate offered
    (the highest high / lowest low of the last two bars, never a tie).
    """
    out = Detection()
    for before, after in zip(bars, bars[1:], strict=False):
        if not follows(before, after) and not before.ends_series:
            out.holes_after.append(before)
    width = LEFT + 1 + RIGHT
    for i in range(LEFT, len(bars) - RIGHT):
        window = bars[i - LEFT : i + RIGHT + 1]
        if len(window) != width:
            continue
        if not all(follows(a, b) for a, b in zip(window, window[1:], strict=False)):
            continue
        if not all(_usable(b) for b in window):
            out.incomplete_centres.append(bars[i])
            continue
        centre = bars[i]
        others = [b for j, b in enumerate(window) if j != LEFT]
        assert centre.high is not None and centre.low is not None
        confirmed_at = window[-1].end
        if all(centre.high > b.high for b in others if b.high is not None):
            out.pivots.append(Pivot("high", centre, confirmed_at, False))
        if all(centre.low < b.low for b in others if b.low is not None):
            out.pivots.append(Pivot("low", centre, confirmed_at, False))
    if live and len(bars) >= 2:
        previous, last = bars[-2], bars[-1]
        if follows(previous, last) and _usable(previous) and _usable(last):
            assert previous.high is not None and last.high is not None
            assert previous.low is not None and last.low is not None
            if previous.high != last.high:
                top = previous if previous.high > last.high else last
                out.provisional.append(Pivot("high", top, None, True))
            if previous.low != last.low:
                bottom = previous if previous.low < last.low else last
                out.provisional.append(Pivot("low", bottom, None, True))
    return out
