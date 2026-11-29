"""Causal signal and volatility estimators on daily closes (research only).

Every function here returns, at index ``t``, a value that uses closes ``<= t``
only. The engine reads decision day ``d`` at index ``d - 1``, so no decision
sees the close of its own day. All arithmetic is float64 on values parsed from
exact archive strings.
"""

from __future__ import annotations

import math

import numpy as np

from .constants import (
    ANNUALISATION_DAYS,
    EWMAC_FAST_SPAN,
    EWMAC_SLOW_SPAN,
    FORECAST_CAP,
    FORECAST_TARGET_ABS,
    TREND_LOOKBACK_DAYS,
    TREND_VOL_SPAN,
)


def _alpha(span: float) -> float:
    return 2.0 / (span + 1.0)


def ewma(values: np.ndarray, span: float) -> np.ndarray:
    """Recursive EWMA, ``adjust=False`` style, seeded with the first value."""
    alpha = _alpha(span)
    out = np.empty_like(values, dtype=np.float64)
    out[0] = values[0]
    for i in range(1, len(values)):
        out[i] = alpha * values[i] + (1.0 - alpha) * out[i - 1]
    return out


def daily_returns(closes: np.ndarray) -> np.ndarray:
    """Simple returns; index 0 is 0 (no prior close)."""
    returns = np.zeros(len(closes), dtype=np.float64)
    returns[1:] = closes[1:] / closes[:-1] - 1.0
    return returns


def ewm_daily_sigma(closes: np.ndarray, span: float) -> np.ndarray:
    """Per-day EWMA of squared simple returns, square-rooted; daily units.

    ``out[t]`` uses returns ``<= t`` only. Zero-mean second moment, the same
    estimator the TREND sizing uses, so the two sizing rules differ only in span.
    """
    squared = daily_returns(closes) ** 2
    return np.sqrt(ewma(squared, span))


def ewmac_normalized(closes: np.ndarray, daily_sigma: np.ndarray) -> np.ndarray:
    """EWMAC divided by price volatility (price units), NaN where undefined."""
    raw = ewma(closes, EWMAC_FAST_SPAN) - ewma(closes, EWMAC_SLOW_SPAN)
    price_vol = closes * daily_sigma
    with np.errstate(divide="ignore", invalid="ignore"):
        normalized = np.where(price_vol > 0, raw / price_vol, np.nan)
    return normalized


def ewmac_forecast(closes: np.ndarray, daily_sigma: np.ndarray) -> np.ndarray:
    """Carver-style forecast with a causal forecast scalar.

    The scalar at ``t`` is ``10 / mean(|normalized|)`` over every defined value
    up to ``t``, so the average absolute forecast tends to 10 without using the
    future. The forecast is capped at +-20.
    """
    normalized = ewmac_normalized(closes, daily_sigma)
    forecast = np.full(len(closes), np.nan)
    abs_sum = 0.0
    count = 0
    for t in range(len(closes)):
        value = normalized[t]
        if not math.isfinite(value):
            continue
        abs_sum += abs(value)
        count += 1
        scalar = FORECAST_TARGET_ABS / (abs_sum / count)
        forecast[t] = min(FORECAST_CAP, max(-FORECAST_CAP, scalar * value))
    return forecast


def trend_signal(closes: np.ndarray) -> np.ndarray:
    """Sign of ``close_t / close_(t-L) - 1`` for each day; 0 when undefined.

    Matches the TREND rule's NO_SIGNAL cases: a missing lookback, or an exact
    zero return, gives no side. Index ``t`` uses closes ``<= t``.
    """
    signal = np.zeros(len(closes), dtype=np.int64)
    for t in range(TREND_LOOKBACK_DAYS, len(closes)):
        ratio = closes[t] / closes[t - TREND_LOOKBACK_DAYS] - 1.0
        if ratio > 0:
            signal[t] = 1
        elif ratio < 0:
            signal[t] = -1
    return signal


def trend_sigma_annual(closes: np.ndarray) -> np.ndarray:
    """The TREND volatility estimate on the same daily closes.

    Uses the newest ``span + 1`` closes ``c_t .. c_(t-20)``, a window of
    ``span`` daily returns weighted ``(1 - alpha)^j`` (newest first), a
    zero-mean second moment, annualised by ``sqrt(365)``. NaN before the window
    is full or when the estimate is not positive, so the entry cannot be sized.
    """
    span = TREND_VOL_SPAN
    alpha = _alpha(span)
    sigma = np.full(len(closes), np.nan)
    for t in range(span, len(closes)):
        weight = 1.0
        total_weight = 0.0
        second_moment = 0.0
        for k in range(span):
            newer = closes[t - k]
            older = closes[t - k - 1]
            daily = newer / older - 1.0
            second_moment += weight * daily * daily
            total_weight += weight
            weight *= 1.0 - alpha
        variance = second_moment / total_weight
        value = math.sqrt(variance) * math.sqrt(ANNUALISATION_DAYS)
        if value > 0:
            sigma[t] = value
    return sigma


def annualise(daily_sigma: np.ndarray) -> np.ndarray:
    return daily_sigma * math.sqrt(ANNUALISATION_DAYS)
