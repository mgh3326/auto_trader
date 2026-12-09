from datetime import date

import pandas as pd

from app.services.technical_math import calculate_rsi_series
from research.upbit_data_recon import quantus as Q


def _row(day, close, **kw):
    return {"candle_date_time_utc": f"{day}T00:00:00", "trade_price": str(close), **kw}


def test_closed_bars_drops_open_day_and_sorts():
    rows = [_row("2026-12-09", 3), _row("2026-12-07", 1), _row("2026-12-08", 2)]
    assert list(Q.closed_bars(rows, date(2026, 12, 8))) == ["2026-12-07", "2026-12-08"]


def test_rsi_ewm_style_equals_app_function():
    values = [100 + (i * 7 % 13) - (i % 5) * 2 + i * 0.3 for i in range(60)]
    app = float(calculate_rsi_series(pd.Series(values)).iloc[-1])
    assert abs(Q.rsi_ewm_style(values) - app) < 1e-9


def test_rsi_wilder_sma_seed_known_value():
    # Wilder's published example series (first RSI(14) value ~70.46)
    prices = [
        44.34,
        44.09,
        44.15,
        43.61,
        44.33,
        44.83,
        45.10,
        45.42,
        45.84,
        46.08,
        45.89,
        46.03,
        45.61,
        46.28,
        46.28,
    ]
    assert abs(Q.rsi_wilder_sma_seed(prices) - 70.46) < 0.05
    assert Q.rsi_wilder_sma_seed(prices[:5]) is None


def test_lookbacks_and_calendar_month():
    values = [100.0] * 5 + [50.0]
    assert abs(Q.lookback_return(values, 1) + 0.5) < 1e-12
    assert Q.calendar_month_back(date(2026, 12, 8), 6) == date(2026, 6, 8)
    assert Q.calendar_month_back(date(2026, 2, 10), 3) == date(2025, 11, 10)
    assert Q.matching_lookbacks([100, 80, 60, 50], -50.0) == [3]


def test_drawdown_and_vol():
    last_vs_peak, deepest = Q.drawdown_from_peak([100, 200, 100, 150])
    assert abs(last_vs_peak + 0.25) < 1e-12 and abs(deepest + 0.5) < 1e-12
    assert Q.annualised_vol([100, 100, 100], periods=365) == 0.0


def test_volume_surge_depends_on_window_choice():
    volumes = [10.0] * 19 + [10.0, 18.5]
    assert Q.volume_surge(volumes, include_today=False) is True
    assert Q.volume_surge(volumes, include_today=True) is False
