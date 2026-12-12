from datetime import date, timedelta
from decimal import Decimal

from app.services import crypto_market_temperature as temperature


def test_synthetic_upbit_breadth_reproduces_2026_12_10_components(monkeypatch):
    end = date(2026, 12, 10)
    sessions = [end - timedelta(days=i) for i in range(400, -1, -1)]
    universe = {}
    for i in range(100):
        baseline = Decimal(100 + i * 10000)
        closes = [baseline] * len(sessions)
        # Exactly three are above their 200-day mean.
        if i < 3:
            closes[-201:-1] = [baseline - 1] * 200
        # Ten are above their 20-day mean, while the other seven stay below
        # their long mean by keeping the older 180 observations higher.
        elif i < 10:
            closes[-200:-1] = [baseline + 1] * 180 + [baseline - 1] * 19
        elif i < 16:
            closes[-20:-2] = [baseline + 1] * 18
            closes[-2] = baseline - 1
        # The overall rising set is exactly sixteen symbols.
        if i < 16:
            closes[-2] = min(closes[-2], baseline - 1)
        closes[-1] = baseline
        universe[f"KRW-C{i:03}"] = {
            day: temperature.Bar(close, baseline * 2, True)
            for day, close in zip(sessions, closes, strict=True)
        }
    original = temperature._evaluate

    def evaluate(component, series, dates, high_dates, indicator=None):
        if component == "overheat_minus_oversold":
            index = int(next(iter(series.values())).close // 10000)
            return -1 if index < 25 else 0
        return original(component, series, dates, high_dates, indicator)

    monkeypatch.setattr(temperature, "_evaluate", evaluate)
    values, _ = temperature.calculate_temperature(universe, sessions)
    assert values == {
        "long_trend": 3,
        "short_trend": 10,
        "rising_share": 16,
        "near_high": 0,
        "overheat_minus_oversold": -25,
    }
    assert temperature.composite(values) == 10.8


def test_stablecoin_base_list_is_static_and_reused():
    assert {"USDT", "USDC", "USD1", "USDE", "USDS"} <= temperature.STABLECOIN_EXCLUSIONS
