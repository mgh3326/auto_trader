"""Point-in-time post-drop range labels for hk 8922."""

from dataclasses import dataclass

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

from research.fib_reaction.bars import BarSeries

DROP_HOURS = 168
RANGE_HOURS = 72
RECENT_HOURS = 720
HOUR = 3600


@dataclass(frozen=True)
class Thresholds:
    drop: float
    range: float


@dataclass(frozen=True)
class Features:
    drop: np.ndarray
    trough: np.ndarray
    span: np.ndarray


def features(series: BarSeries) -> Features:
    """For each window end, record the maximum ordered decline and its trough."""
    if series.minutes != 60:
        raise ValueError("regime-v1 requires closed hourly bars")
    drop = np.full(len(series), np.nan)
    trough = np.full(len(series), -1)
    span = np.full(len(series), np.nan)
    for start, end in series.segments():
        highs, lows = series.h[start:end], series.lo[start:end]
        if len(highs) >= DROP_HOURS:
            hi = sliding_window_view(highs, DROP_HOURS)[:, :-1]
            lo = sliding_window_view(lows, DROP_HOURS)[:, 1:]
            peak = np.maximum.accumulate(hi, axis=1)
            declines = (peak - lo) / peak
            # Equal maxima use the earliest trough. Same-bar highs never qualify.
            offset = declines.argmax(axis=1) + 1
            rows = np.arange(len(offset))
            drop[start + DROP_HOURS - 1 : end] = np.maximum(
                0, declines[rows, offset - 1]
            )
            trough[start + DROP_HOURS - 1 : end] = start + rows + offset
        if len(highs) >= RANGE_HOURS:
            hi = sliding_window_view(highs, RANGE_HOURS).max(axis=1)
            lo = sliding_window_view(lows, RANGE_HOURS).min(axis=1)
            first = start + RANGE_HOURS - 1
            span[first:end] = (hi - lo) / series.c[first:end]
    return Features(drop, trough, span)


def freeze(series: BarSeries, start: int, end: int) -> Thresholds:
    """Fit linear percentiles on windows wholly inside exploration."""
    first = max(0, (start - series.t0 + HOUR - 1) // HOUR)
    last = min(len(series), (end - series.t0) // HOUR - 1)
    if last < first:
        raise ValueError("empty exploration window")
    selection = slice(first, last + 1)
    sample = BarSeries(
        series.symbol,
        series.tf,
        series.minutes,
        series.start(first),
        series.ok[selection],
        series.o[selection],
        series.h[selection],
        series.lo[selection],
        series.c[selection],
        start,
        end,
    )
    data = features(sample)
    return Thresholds(
        float(np.quantile(data.drop[np.isfinite(data.drop)], 0.80)),
        float(np.quantile(data.span[np.isfinite(data.span)], 0.40)),
    )


def classify(series: BarSeries, thresholds: Thresholds) -> np.ndarray:
    """A valid range can qualify against any already observed recent large drop."""
    data = features(series)
    event = np.flatnonzero((data.drop > 0) & (data.drop >= thresholds.drop))
    trough = data.trough[event]
    floor = series.lo[trough] * (1 - 0.5 * data.drop[event])
    labels = np.zeros(len(series), dtype=bool)
    for i in np.flatnonzero(data.span <= thresholds.range):
        first = event.searchsorted(i - RECENT_HOURS)
        last = event.searchsorted(i, side="right")
        recent = (trough[first:last] >= i - RECENT_HOURS) & (trough[first:last] < i)
        labels[i] = np.any(recent & (series.c[i] >= floor[first:last]))
    return labels


def at_confirmation(series: BarSeries, labels: np.ndarray, confirmed_at: int) -> str:
    """Use the last closed 1h bar, including at a simultaneous 4h close."""
    i = (confirmed_at - series.t0) // HOUR - 1
    if i < 0 or i >= len(series) or not series.ok[i]:
        raise ValueError(f"missing closed hourly bar at {confirmed_at}")
    return "R" if labels[i] else "N"
