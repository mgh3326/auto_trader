"""Rebuild the figures quantus.kr shows for a coin from public Upbit daily bars.

Only definitions are compared. A quantus price is never an input to anything
here: every number is computed from Upbit bars and then checked against the
text quantus prints on its public ``/signal/stock/KRW-<coin>`` page.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Mapping, Sequence
from datetime import date, timedelta
from typing import Any

Bars = Mapping[str, Mapping[str, Any]]  # ISO UTC date -> Upbit day candle


def closed_bars(
    rows: Sequence[Mapping[str, Any]], asof: date
) -> dict[str, Mapping[str, Any]]:
    """Daily bars dated ``<= asof``. An Upbit day bar is dated by its UTC open
    (``candle_date_time_utc``) and runs 09:00 KST to 09:00 KST next day."""
    out = {r["candle_date_time_utc"][:10]: r for r in rows}
    return {d: out[d] for d in sorted(out) if d <= asof.isoformat()}


def closes(bars: Bars) -> list[float]:
    return [float(bars[d]["trade_price"]) for d in sorted(bars)]


def rsi_wilder_sma_seed(values: Sequence[float], period: int = 14) -> float | None:
    """Textbook Wilder RSI: first averages are the plain mean of the first ``period`` changes."""
    if len(values) < period + 1:
        return None
    deltas = [b - a for a, b in zip(values, values[1:], strict=False)]
    gains = [max(d, 0.0) for d in deltas]
    losses = [max(-d, 0.0) for d in deltas]
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for g, ls in zip(gains[period:], losses[period:], strict=True):
        avg_gain = (avg_gain * (period - 1) + g) / period
        avg_loss = (avg_loss * (period - 1) + ls) / period
    if avg_loss == 0:
        return None
    return 100 - 100 / (1 + avg_gain / avg_loss)


def rsi_ewm_style(values: Sequence[float], period: int = 14) -> float | None:
    """AT's ``technical_math.calculate_rsi_series``: pandas ``ewm(alpha=1/period,
    adjust=False, min_periods=period)`` over the gain/loss series whose first
    element is 0 (a NaN diff becomes 0.0)."""
    if len(values) < period + 1:
        return None
    alpha = 1 / period
    gains = [0.0] + [max(b - a, 0.0) for a, b in zip(values, values[1:], strict=False)]
    losses = [0.0] + [max(a - b, 0.0) for a, b in zip(values, values[1:], strict=False)]
    ag, al = gains[0], losses[0]
    for g, ls in zip(gains[1:], losses[1:], strict=True):
        ag = alpha * g + (1 - alpha) * ag
        al = alpha * ls + (1 - alpha) * al
    if al == 0:
        return None
    return 100 - 100 / (1 + ag / al)


def lookback_return(values: Sequence[float], bars_back: int) -> float:
    return values[-1] / values[-1 - bars_back] - 1


def calendar_month_back(asof: date, months: int) -> date:
    month = asof.month - months
    year = asof.year
    while month <= 0:
        month += 12
        year -= 1
    return date(year, month, asof.day)


def matching_lookbacks(values: Sequence[float], target_pct: float) -> list[int]:
    """Bar counts N whose N-bar return, rounded to one decimal percent, equals ``target_pct``."""
    return [
        n
        for n in range(1, len(values))
        if round(lookback_return(values, n) * 100, 1) == target_pct
    ]


def annualised_vol(
    values: Sequence[float], *, periods: int = 365, log: bool = True
) -> float:
    steps = [
        (math.log(b / a) if log else b / a - 1)
        for a, b in zip(values, values[1:], strict=False)
    ]
    return statistics.stdev(steps) * math.sqrt(periods)


def drawdown_from_peak(values: Sequence[float]) -> tuple[float, float]:
    """(last vs highest value, deepest peak-to-trough fall), both as fractions."""
    peak = values[0]
    deepest = 0.0
    for v in values:
        peak = max(peak, v)
        deepest = min(deepest, v / peak - 1)
    return values[-1] / max(values) - 1, deepest


def volume_surge(
    volumes: Sequence[float],
    *,
    window: int = 20,
    mult: float = 1.8,
    include_today: bool,
) -> bool:
    """quantus: ``volume >= mean(last 20 days) * 1.8``; whether today is inside
    the mean is not stated on the page, so both readings are computed."""
    today = volumes[-1]
    base = volumes[-window:] if include_today else volumes[-1 - window : -1]
    return today >= statistics.fmean(base) * mult


def date_range(start: date, end: date) -> list[date]:
    return [start + timedelta(days=i) for i in range((end - start).days + 1)]
