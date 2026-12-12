"""Confirmed pivots and swing legs, mechanical and causal (hk 8846).

A pivot high is a bar whose high is strictly greater than the highs of the
``PIVOT_K`` bars before and after it (a pivot low mirrors on the lows). It is
only *known* when its second right bar has closed: ``conf_i = pivot_i + K`` is
the bar whose close confirms it (same rule as AT retro ``pivot_levels``, hk 8830).

A leg joins two consecutive confirmed pivots of opposite kind (an up-leg ends on
a pivot high, a down-leg on a pivot low). Pivots are processed strictly in
confirmation order, so a leg exists from the close of its end pivot's
confirmation bar and never earlier. When a more extreme pivot of the same kind
is confirmed before an opposite one, the leg is re-issued from the same start to
the new end (an extension); nothing about the old leg is rewritten. The size
filter keeps a leg only when ``|end - start| >= LEG_MIN_ATR x ATR(conf bar)``.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass

import numpy as np

from . import config as C
from .bars import BarSeries


@dataclass(frozen=True)
class Leg:
    symbol: str
    tf: str
    direction: int  # +1 up-leg (low -> high), -1 down-leg (high -> low)
    start_i: int
    end_i: int
    start_price: float
    end_price: float
    conf_i: int  # index of the bar whose close confirms the end pivot
    atr: float  # ATR(14) at conf_i
    seg_end: int  # exclusive end of the leg's segment (nothing is read past it)
    leg_id: str
    conf_end_t: int  # epoch seconds: the moment the leg becomes known

    @property
    def size(self) -> float:
        return abs(self.end_price - self.start_price)


def wilder_atr(
    h: np.ndarray, lo: np.ndarray, c: np.ndarray, period: int = C.ATR_PERIOD
) -> np.ndarray:
    """Wilder ATR over one segment; NaN until ``period`` true ranges exist."""

    n = len(h)
    out = np.full(n, np.nan)
    if n <= period:
        return out
    tr = np.empty(n)
    tr[0] = h[0] - lo[0]
    prev = c[:-1]
    tr[1:] = np.maximum.reduce(
        [h[1:] - lo[1:], np.abs(h[1:] - prev), np.abs(lo[1:] - prev)]
    )
    atr = tr[1 : period + 1].mean()
    out[period] = atr
    for i in range(period + 1, n):
        atr = (atr * (period - 1) + tr[i]) / period
        out[i] = atr
    return out


def pivot_flags(
    h: np.ndarray, lo: np.ndarray, k: int = C.PIVOT_K
) -> tuple[np.ndarray, np.ndarray]:
    """Strict pivot-high / pivot-low flags (False within ``k`` of either end)."""

    n = len(h)
    ph = np.zeros(n, dtype=bool)
    pl = np.zeros(n, dtype=bool)
    if n < 2 * k + 1:
        return ph, pl
    centre = slice(k, n - k)
    hi_ok = np.ones(n - 2 * k, dtype=bool)
    lo_ok = np.ones(n - 2 * k, dtype=bool)
    for s in range(1, k + 1):
        hi_ok &= h[centre] > h[k - s : n - k - s]
        hi_ok &= h[centre] > h[k + s : n - k + s]
        lo_ok &= lo[centre] < lo[k - s : n - k - s]
        lo_ok &= lo[centre] < lo[k + s : n - k + s]
    ph[centre] = hi_ok
    pl[centre] = lo_ok
    return ph, pl


def build_legs(series: BarSeries) -> tuple[list[Leg], Counter]:
    """All size-filtered legs of every segment of ``series``, in confirmation order."""

    legs: list[Leg] = []
    counts: Counter = Counter()
    for a, b in series.segments():
        _segment_legs(series, a, b, legs, counts)
    legs.sort(key=lambda lg: (lg.conf_i, lg.start_i))
    return legs, counts


def _segment_legs(
    series: BarSeries, a: int, b: int, legs: list[Leg], counts: Counter
) -> None:
    h, lo, c = series.h[a:b], series.lo[a:b], series.c[a:b]
    atr = wilder_atr(h, lo, c)
    ph, pl = pivot_flags(h, lo)
    k = C.PIVOT_K
    counts["bars"] += b - a
    both = ph & pl
    counts["outside_bar_pivots_skipped"] += int(both.sum())
    ph &= ~both
    pl &= ~both
    counts["pivot_highs"] += int(ph.sum())
    counts["pivot_lows"] += int(pl.sum())
    order = np.flatnonzero(ph | pl)  # ascending pivot index == ascending confirmation
    prev: tuple[int, float, int] | None = (
        None  # (idx, price, kind) kind +1 high, -1 low
    )
    anchor: tuple[int, float, int] | None = None
    for i in order:
        kind = 1 if ph[i] else -1
        price = float(h[i] if kind == 1 else lo[i])
        pivot = (int(i), price, kind)
        if anchor is None:
            anchor = pivot
            continue
        if kind != anchor[2]:
            prev, anchor = anchor, pivot
            counts["alternating_pivots"] += 1
        else:
            more_extreme = price > anchor[1] if kind == 1 else price < anchor[1]
            if not more_extreme:
                counts["ignored_same_kind_pivots"] += 1
                continue
            anchor = pivot
            counts["extensions"] += 1
            if prev is None:
                continue
        assert prev is not None
        _emit(series, a, b, atr, prev, anchor, k, legs, counts)


def _emit(series, a, b, atr, start, end, k, legs, counts) -> None:
    conf_local = end[0] + k
    atr_c = atr[conf_local]
    if not np.isfinite(atr_c) or atr_c <= 0:
        counts["legs_no_atr"] += 1
        return
    size = abs(end[1] - start[1])
    if size < C.LEG_MIN_ATR * atr_c:
        counts["legs_too_small"] += 1
        return
    direction = 1 if end[2] == 1 else -1
    gs, ge, gc = a + start[0], a + end[0], a + conf_local
    counts["legs"] += 1
    legs.append(
        Leg(
            symbol=series.symbol,
            tf=series.tf,
            direction=direction,
            start_i=gs,
            end_i=ge,
            start_price=start[1],
            end_price=end[1],
            conf_i=gc,
            atr=float(atr_c),
            seg_end=b,
            leg_id=f"{series.symbol}:{series.tf}:{series.start(gs)}:{series.start(ge)}",
            conf_end_t=series.end(gc),
        )
    )
