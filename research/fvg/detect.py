"""Closed-bar fvg-v1 geometry and first contact timestamps."""

from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal

import numpy as np

from research.fib_reaction.bars import BarSeries
from research.fib_reaction.legs import pivot_flags
from research.order_block.config import EXPIRY_BARS, LADDER, PIVOT_K


@dataclass(frozen=True)
class Box:
    """Prices in trade direction. Shorts use negated prices with high/low swapped."""

    sign: int
    formed_i: int
    confirmed_at: int
    top: float
    bottom: float
    stop: float
    anchor_i: int
    segment_end: int

    @property
    def mid(self) -> float:
        return (self.top + self.bottom) / 2

    @property
    def width_pct(self) -> float:
        return (self.top - self.bottom) / abs(self.mid)

    @property
    def risk(self) -> float:
        return sum(
            weight * (getattr(self, level) - self.stop) for level, weight in LADDER
        )


def directional(series: BarSeries, sign: int) -> tuple[np.ndarray, ...]:
    if sign > 0:
        return series.h, series.lo, series.c
    return -series.lo, -series.h, -series.c


def segments(
    series: BarSeries, sessions: Sequence[object] | None
) -> Iterator[tuple[int, int]]:
    for start, end in series.segments():
        if sessions is not None:
            for i in range(start + 1, end):
                if sessions[i] != sessions[i - 1]:
                    yield start, i
                    start = i
        yield start, end


def detect(
    series: BarSeries, sessions: Sequence[object] | None = None
) -> Iterator[tuple[Box, Box | None, str | None]]:
    """Yield each box and its control or a control exclusion, in each segment."""

    views = {sign: directional(series, sign) for sign in (1, -1)}
    for start, end in segments(series, sessions):
        if end - start < 3:
            continue
        gaps = []
        swings_by_sign = {}
        for sign, (high, low, _) in views.items():
            _, lows = pivot_flags(high[start:end], low[start:end], PIVOT_K)
            swings_by_sign[sign] = np.flatnonzero(lows) + start
            gaps.extend(
                (int(i) + start, sign)
                for i in np.flatnonzero(high[start : end - 2] < low[start + 2 : end])
            )
        known_spans = set()
        for b1, sign in sorted(gaps):
            high, low, _ = views[sign]
            swings = swings_by_sign[sign]
            b3 = b1 + 2
            swing_pos = int(np.searchsorted(swings, b3 - PIVOT_K, side="left")) - 1
            swing = int(swings[swing_pos]) if swing_pos >= 0 else None
            anchor = swing if swing is not None and b1 - swing <= 48 else b1
            box = Box(
                sign,
                b3,
                series.end(b3),
                float(low[b3]),
                float(high[b1]),
                float(low[anchor : b3 + 1].min()),
                anchor,
                end,
            )
            known_spans.add(
                real_span(box, Decimal(str(box.bottom)), Decimal(str(box.top)))
            )
            control = translate(box, low, swing)
            if control is None:
                yield box, None, "control_no_swing"
            elif control[1] in known_spans:
                yield box, None, "control_is_fvg"
            else:
                yield box, control[0], None


def real_span(box: Box, bottom: Decimal, top: Decimal) -> tuple[Decimal, Decimal]:
    return (bottom, top) if box.sign > 0 else (-top, -bottom)


def translate(
    box: Box, low: np.ndarray, swing: int | None
) -> tuple[Box, tuple[Decimal, Decimal]] | None:
    if swing is None:
        return None
    stop = float(low[swing])
    shift = Decimal(str(stop)) - Decimal(str(box.stop))
    bottom = Decimal(str(box.bottom)) + shift
    top = Decimal(str(box.top)) + shift
    return (
        replace(box, top=float(top), bottom=float(bottom), stop=stop, anchor_i=swing),
        real_span(box, bottom, top),
    )


CONTACT_STATES = (
    "untouched",
    "touched_top",
    "touched_mid",
    "touched_bottom",
    "closed_through",
    "stopped",
    "inverted_retest",
)


def contacts(
    series: BarSeries, box: Box, view: tuple[np.ndarray, ...] | None = None
) -> dict[str, int]:
    """First timestamp of each event; later events do not erase earlier ones."""

    high, low, close = view if view is not None else directional(series, box.sign)
    first = box.formed_i + 1
    last = min(first + EXPIRY_BARS, box.segment_end)
    events = {"untouched": box.confirmed_at}
    conditions = (
        low[first:last] <= box.top,
        low[first:last] <= box.mid,
        low[first:last] <= box.bottom,
        close[first:last] < box.bottom,
        low[first:last] <= box.stop,
    )
    for name, condition in zip(CONTACT_STATES[1:-1], conditions, strict=True):
        indices = np.flatnonzero(condition)
        if indices.size:
            events[name] = series.end(first + int(indices[0]))
    if "closed_through" in events:
        start = (events["closed_through"] - series.t0) // (series.minutes * 60)
        indices = np.flatnonzero(
            (high[start:last] >= box.bottom) & (close[start:last] < box.bottom)
        )
        if indices.size:
            events["inverted_retest"] = series.end(start + int(indices[0]))
    return events
