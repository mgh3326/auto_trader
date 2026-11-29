from __future__ import annotations

import math

import numpy as np

from research.usdm_trend_baseline.constants import ANNUALISATION_DAYS
from research.usdm_trend_baseline.signals import (
    daily_returns,
    ewm_daily_sigma,
    ewmac_forecast,
    trend_sigma_annual,
    trend_signal,
)


def _path(n: int = 320) -> np.ndarray:
    rng = np.random.RandomState(7301)
    return 100.0 * np.exp(np.cumsum(rng.normal(0.0, 0.02, n)))


def test_ewmac_forecast_at_t_ignores_later_closes() -> None:
    closes = _path()
    sigma = ewm_daily_sigma(closes, 36)
    base = ewmac_forecast(closes, sigma)
    changed = closes.copy()
    changed[200:] *= 1.5  # only closes after index 199 change
    later = ewmac_forecast(changed, ewm_daily_sigma(changed, 36))
    np.testing.assert_allclose(base[:200], later[:200], equal_nan=True)


def test_ewmac_forecast_is_capped_and_defined_after_warmup() -> None:
    closes = _path()
    forecast = ewmac_forecast(closes, ewm_daily_sigma(closes, 36))
    finite = forecast[np.isfinite(forecast)]
    assert finite.size > 0
    assert np.max(np.abs(finite)) <= 20.0


def test_trend_signal_is_sign_of_sixty_day_return_and_zero_before_lookback() -> None:
    up = np.linspace(100.0, 200.0, 100)
    down = np.linspace(200.0, 100.0, 100)
    assert np.all(trend_signal(up)[:60] == 0)
    assert trend_signal(up)[60] == 1
    assert trend_signal(down)[60] == -1


def test_trend_sigma_matches_the_documented_formula() -> None:
    factors = np.where(np.arange(59) % 2 == 0, 1.02, 0.99)
    closes = np.concatenate(([100.0], 100.0 * np.cumprod(factors)))
    t = 40
    alpha = 2.0 / 21.0
    weight, total, second = 1.0, 0.0, 0.0
    for k in range(20):
        daily = closes[t - k] / closes[t - k - 1] - 1.0
        second += weight * daily * daily
        total += weight
        weight *= 1.0 - alpha
    expected = math.sqrt(second / total) * math.sqrt(ANNUALISATION_DAYS)
    assert math.isclose(trend_sigma_annual(closes)[t], expected, rel_tol=1e-12)


def test_trend_sigma_is_nan_on_a_flat_path() -> None:
    assert np.all(np.isnan(trend_sigma_annual(np.full(40, 100.0))[20:]))


def test_daily_returns_start_at_zero() -> None:
    returns = daily_returns(np.array([100.0, 110.0, 99.0]))
    assert returns[0] == 0.0
    assert math.isclose(returns[1], 0.1)
