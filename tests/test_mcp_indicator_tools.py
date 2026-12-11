"""
Tests for MCP indicator tools.

This module tests get_indicators, fetch helpers, RSI map, volume profile,
and support/resistance indicator functionality.
"""

from datetime import date
from unittest.mock import AsyncMock

import numpy as np
import pandas as pd
import pytest

import app.services.brokers.upbit.client as upbit_service
import app.services.brokers.yahoo.client as yahoo_service
from app.mcp_server.tooling import (
    market_data_indicators,
    portfolio_holdings,
)
from app.services.daily_indicators import project_indicators
from tests._mcp_tooling_support import (
    _patch_runtime_attr,
    _single_row_df,
    build_tools,
)


@pytest.mark.asyncio
async def test_get_indicators_reuses_only_matching_settled_input(monkeypatch):
    tools = build_tools()
    close = pd.Series([100 + index % 7 for index in range(250)], dtype=float)
    frame = pd.DataFrame({"close": close, "high": close + 2, "low": close - 1})
    day = date(2026, 12, 10)
    row = project_indicators(frame.to_dict("records")) | {"venue": "KRX"}
    indicators = ["rsi", "atr", "sma"]
    fetch = AsyncMock(return_value=frame)
    _patch_runtime_attr(monkeypatch, "_fetch_ohlcv_for_indicators", fetch)
    read = AsyncMock(return_value=[row])
    monkeypatch.setattr(market_data_indicators, "read_daily_indicators", read)

    legacy = await tools["get_indicators"]("005930", indicators=indicators)
    assert "error" not in legacy
    read.assert_not_awaited()
    frame.attrs["daily_indicator_key"] = ("kr", "KRX", day)
    legacy_rsi = market_data_indicators._calculate_rsi
    calls = []

    def calculate(close):
        calls.append(len(close))
        return legacy_rsi(close)

    monkeypatch.setattr(market_data_indicators, "_calculate_rsi", calculate)
    assert await tools["get_indicators"]("005930", indicators=indicators) == legacy
    assert read.await_args.args[1:4] == ("kr", ["005930"], day)
    assert calls == []
    frame.loc[249, "close"] = 90
    revised = await tools["get_indicators"]("005930", indicators=indicators)
    assert calls == [250]
    frame.attrs.clear()
    assert await tools["get_indicators"]("005930", indicators=indicators) == revised
    assert revised != legacy


@pytest.mark.asyncio
async def test_get_indicators_supports_new_indicators(monkeypatch):
    tools = build_tools()
    rows = 80
    close = pd.Series([100.0 + i * 0.2 + np.sin(i) for i in range(rows)])
    df = pd.DataFrame(
        {
            "close": close,
            "high": close + 1.5,
            "low": close - 1.5,
            "volume": pd.Series([1000.0 + i * 10 for i in range(rows)]),
        }
    )

    _patch_runtime_attr(
        monkeypatch, "_fetch_ohlcv_for_indicators", AsyncMock(return_value=df)
    )

    result = await tools["get_indicators"](
        "KRW-BTC", indicators=["adx", "stoch_rsi", "obv"]
    )

    assert "error" not in result
    assert "indicators" in result
    assert "adx" in result["indicators"]
    assert "stoch_rsi" in result["indicators"]
    assert "obv" in result["indicators"]
    assert set(result["indicators"]["adx"].keys()) == {"adx", "plus_di", "minus_di"}
    assert set(result["indicators"]["stoch_rsi"].keys()) == {"k", "d"}
    assert set(result["indicators"]["obv"].keys()) == {"obv", "signal", "divergence"}


@pytest.mark.asyncio
async def test_get_indicators_plain_alpha_symbol_requires_market(monkeypatch):
    tools = build_tools()
    fetch_mock = AsyncMock()
    _patch_runtime_attr(monkeypatch, "_fetch_ohlcv_for_indicators", fetch_mock)

    with pytest.raises(ValueError) as exc_info:
        await tools["get_indicators"]("ETC", indicators=["rsi"])

    assert str(exc_info.value) == (
        "market is required for plain alphabetic symbols. Use market='us' "
        "for US equities, or provide KRW-/USDT- prefixed symbol for crypto."
    )
    fetch_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_indicators_plain_alpha_symbol_rejects_empty_market(monkeypatch):
    tools = build_tools()
    fetch_mock = AsyncMock()
    _patch_runtime_attr(monkeypatch, "_fetch_ohlcv_for_indicators", fetch_mock)

    with pytest.raises(ValueError) as exc_info:
        await tools["get_indicators"]("ETC", indicators=["rsi"], market="")

    assert str(exc_info.value) == (
        "market is required for plain alphabetic symbols. Use market='us' "
        "for US equities, or provide KRW-/USDT- prefixed symbol for crypto."
    )
    fetch_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_indicators_rejects_invalid_indicator_with_new_valid_options():
    tools = build_tools()

    with pytest.raises(ValueError, match="Invalid indicator") as exc_info:
        await tools["get_indicators"]("KRW-BTC", indicators=["not_a_real_indicator"])

    message = str(exc_info.value)
    assert "Valid options" in message
    assert "adx" in message
    assert "stoch_rsi" in message
    assert "obv" in message


@pytest.mark.asyncio
async def test_get_indicators_obv_returns_error_when_volume_column_missing(monkeypatch):
    tools = build_tools()
    rows = 40
    close = pd.Series([100.0 + i * 0.1 for i in range(rows)])
    df_no_volume = pd.DataFrame(
        {
            "close": close,
            "high": close + 1.0,
            "low": close - 1.0,
        }
    )

    _patch_runtime_attr(
        monkeypatch,
        "_fetch_ohlcv_for_indicators",
        AsyncMock(return_value=df_no_volume),
    )

    result = await tools["get_indicators"]("AAPL", indicators=["obv"], market="us")

    assert result["source"] == "yahoo"
    assert "error" in result
    assert "Missing required columns" in result["error"]
    assert "volume" in result["error"]


@pytest.mark.asyncio
async def test_get_indicators_crypto_uses_ticker_price(monkeypatch):
    tools = build_tools()
    rows = 40
    close = pd.Series([100.0 + i for i in range(rows)])
    df = pd.DataFrame(
        {
            "date": pd.date_range("2026-01-01", periods=rows, freq="D").date,
            "open": close - 1,
            "high": close + 1,
            "low": close - 2,
            "close": close,
            "volume": pd.Series([1000.0 + i for i in range(rows)]),
            "value": pd.Series([1000000.0 + i for i in range(rows)]),
        }
    )

    _patch_runtime_attr(
        monkeypatch,
        "_fetch_ohlcv_for_indicators",
        AsyncMock(return_value=df),
    )
    ticker_mock = AsyncMock(return_value={"KRW-BTC": 123456789.0})
    monkeypatch.setattr(upbit_service, "fetch_multiple_current_prices", ticker_mock)

    result = await tools["get_indicators"]("KRW-BTC", indicators=["rsi"])

    assert "error" not in result
    assert result["price"] == pytest.approx(123456789.0)
    ticker_mock.assert_awaited_once_with(["KRW-BTC"])


@pytest.mark.asyncio
async def test_get_indicators_crypto_rsi_uses_existing_ohlcv_and_ticker(monkeypatch):
    tools = build_tools()
    rows = 40
    close = pd.Series([100.0 + i for i in range(rows)])
    df = pd.DataFrame(
        {
            "date": pd.date_range("2026-01-01", periods=rows, freq="D").date,
            "open": close - 1,
            "high": close + 1,
            "low": close - 2,
            "close": close,
            "volume": pd.Series([1000.0 + i for i in range(rows)]),
            "value": pd.Series([1000000.0 + i for i in range(rows)]),
        }
    )

    _patch_runtime_attr(
        monkeypatch,
        "_fetch_ohlcv_for_indicators",
        AsyncMock(return_value=df),
    )
    monkeypatch.setattr(
        upbit_service,
        "fetch_multiple_current_prices",
        AsyncMock(return_value={"KRW-BTC": 50.0}),
    )

    result = await tools["get_indicators"]("KRW-BTC", indicators=["rsi"])
    expected_rsi = market_data_indicators._compute_crypto_realtime_rsi_from_frame(
        df,
        50.0,
    )

    assert "error" not in result
    assert result["indicators"]["rsi"]["14"] == expected_rsi


@pytest.mark.asyncio
async def test_get_indicators_crypto_ticker_failure_falls_back_to_close(monkeypatch):
    tools = build_tools()
    rows = 40
    close = pd.Series([100.0 + i for i in range(rows)])
    df = pd.DataFrame(
        {
            "date": pd.date_range("2026-01-01", periods=rows, freq="D").date,
            "open": close - 1,
            "high": close + 1,
            "low": close - 2,
            "close": close,
            "volume": pd.Series([1000.0 + i for i in range(rows)]),
            "value": pd.Series([1000000.0 + i for i in range(rows)]),
        }
    )

    _patch_runtime_attr(
        monkeypatch,
        "_fetch_ohlcv_for_indicators",
        AsyncMock(return_value=df),
    )
    ticker_mock = AsyncMock(side_effect=RuntimeError("ticker unavailable"))
    monkeypatch.setattr(upbit_service, "fetch_multiple_current_prices", ticker_mock)

    result = await tools["get_indicators"]("KRW-BTC", indicators=["rsi"])

    assert "error" not in result
    assert result["price"] == float(df["close"].iloc[-1])
    ticker_mock.assert_awaited_once_with(["KRW-BTC"])


@pytest.mark.asyncio
async def test_portfolio_indicators_crypto_rsi_uses_existing_ohlcv_and_ticker(
    monkeypatch,
):
    rows = 40
    close = pd.Series([100.0 + i for i in range(rows)])
    df = pd.DataFrame(
        {
            "date": pd.date_range("2026-01-01", periods=rows, freq="D").date,
            "open": close - 1,
            "high": close + 1,
            "low": close - 2,
            "close": close,
            "volume": pd.Series([1000.0 + i for i in range(rows)]),
            "value": pd.Series([1000000.0 + i for i in range(rows)]),
        }
    )

    monkeypatch.setattr(
        portfolio_holdings,
        "_fetch_ohlcv_for_indicators",
        AsyncMock(return_value=df),
    )
    monkeypatch.setattr(
        upbit_service,
        "fetch_multiple_current_prices",
        AsyncMock(return_value={"KRW-BTC": 65.0}),
    )

    result = await portfolio_holdings._get_indicators_impl(
        "KRW-BTC", indicators=["rsi"], market="crypto"
    )
    expected_rsi = market_data_indicators._compute_crypto_realtime_rsi_from_frame(
        df,
        65.0,
    )

    assert "error" not in result
    assert result["indicators"]["rsi"]["14"] == expected_rsi


@pytest.mark.asyncio
async def test_portfolio_indicators_crypto_ticker_failure_falls_back_to_close(
    monkeypatch,
):
    rows = 40
    close = pd.Series([100.0 + i for i in range(rows)])
    df = pd.DataFrame(
        {
            "date": pd.date_range("2026-01-01", periods=rows, freq="D").date,
            "open": close - 1,
            "high": close + 1,
            "low": close - 2,
            "close": close,
            "volume": pd.Series([1000.0 + i for i in range(rows)]),
            "value": pd.Series([1000000.0 + i for i in range(rows)]),
        }
    )

    monkeypatch.setattr(
        portfolio_holdings,
        "_fetch_ohlcv_for_indicators",
        AsyncMock(return_value=df),
    )
    ticker_mock = AsyncMock(side_effect=RuntimeError("ticker unavailable"))
    monkeypatch.setattr(upbit_service, "fetch_multiple_current_prices", ticker_mock)

    result = await portfolio_holdings._get_indicators_impl(
        "KRW-BTC", indicators=["rsi"], market="crypto"
    )

    assert "error" not in result
    assert result["price"] == float(df["close"].iloc[-1])
    ticker_mock.assert_awaited_once_with(["KRW-BTC"])


@pytest.mark.asyncio
async def test_fetch_ohlcv_for_indicators_crypto_uses_upbit_service_boundary(
    monkeypatch,
):
    from unittest.mock import patch

    service_df = pd.DataFrame(
        {
            "date": [date(2026, 2, 13), date(2026, 2, 14)],
            "open": [100.0, 101.0],
            "high": [110.0, 111.0],
            "low": [90.0, 91.0],
            "close": [105.0, 106.0],
            "volume": [1000.0, 1001.0],
            "value": [100000.0, 100100.0],
        }
    )
    service_mock = AsyncMock(return_value=service_df)

    with (
        patch(
            "app.services.daily_candles.repository.DailyCandlesRepository.fetch_recent",
            new=AsyncMock(return_value=[]),
        ),
        patch(
            "app.services.daily_candles.repository.DailyCandlesRepository.upsert_rows",
            new=AsyncMock(return_value=2),
        ),
        patch("app.services.brokers.upbit.client.fetch_ohlcv", service_mock),
    ):
        result = await market_data_indicators._fetch_ohlcv_for_indicators(
            "KRW-BTC", "crypto", count=2
        )

    assert len(result) == 2
    service_mock.assert_awaited_once_with(
        market="KRW-BTC",
        days=2,
        period="day",
    )


@pytest.mark.asyncio
async def test_fetch_ohlcv_for_indicators_kr_uses_un_market(monkeypatch):
    from unittest.mock import patch

    service_df = _single_row_df()
    fetch_called_with: dict[str, object] = {}

    async def mock_fetch_kr_daily(
        *, kis, code, n, market="J", period="D", end_date=None
    ):
        fetch_called_with["code"] = code
        fetch_called_with["market"] = market
        fetch_called_with["n"] = n
        fetch_called_with["period"] = period
        return service_df

    with (
        patch(
            "app.services.daily_candles.repository.DailyCandlesRepository.fetch_recent",
            new=AsyncMock(return_value=[]),
        ),
        patch(
            "app.services.daily_candles.repository.DailyCandlesRepository.upsert_rows",
            new=AsyncMock(return_value=1),
        ),
        patch(
            "app.services.daily_candles.kis_daily_fetcher.fetch_kr_daily_unclamped",
            side_effect=mock_fetch_kr_daily,
        ),
    ):
        result = await market_data_indicators._fetch_ohlcv_for_indicators(
            "005930", "equity_kr", count=300
        )

    assert len(result) == 1
    assert fetch_called_with["code"] == "005930"
    assert fetch_called_with["market"] == "J"
    assert fetch_called_with["n"] == 300
    assert fetch_called_with["period"] == "D"


@pytest.mark.asyncio
async def test_fetch_ohlcv_for_volume_profile_kr_uses_j_market(monkeypatch):
    service_df = _single_row_df()
    called: dict[str, object] = {}
    cache_called: dict[str, object] = {}

    class DummyKISClient:
        async def inquire_daily_itemchartprice(self, code, market, n, period):
            called["code"] = code
            called["market"] = market
            called["n"] = n
            called["period"] = period
            return service_df

    async def mock_get_candles(symbol, count, period, raw_fetcher, route=None):
        cache_called["symbol"] = symbol
        cache_called["count"] = count
        cache_called["period"] = period
        return await raw_fetcher(count)

    monkeypatch.setattr(market_data_indicators, "KISClient", DummyKISClient)
    monkeypatch.setattr(
        market_data_indicators.kis_ohlcv_cache, "get_candles", mock_get_candles
    )

    result = await market_data_indicators._fetch_ohlcv_for_volume_profile(
        "005930", "equity_kr", period_days=60
    )

    assert len(result) == 1
    assert cache_called["symbol"] == "005930"
    assert cache_called["count"] == 60
    assert cache_called["period"] == "day"
    assert called["code"] == "005930"
    assert called["market"] == "J"
    assert called["n"] == 60
    assert called["period"] == "D"


@pytest.mark.asyncio
async def test_compute_crypto_realtime_rsi_map_uses_single_batch_ticker_call(
    monkeypatch,
):
    btc_close = pd.Series([100.0 + i for i in range(40)])
    eth_close = pd.Series([200.0 + i for i in range(40)])
    dfs = {
        "KRW-BTC": pd.DataFrame({"close": btc_close}),
        "KRW-ETH": pd.DataFrame({"close": eth_close}),
    }

    async def fake_fetch_ohlcv(symbol: str, market_type: str, count: int = 250):
        assert market_type == "crypto"
        assert count == 200
        return dfs[symbol]

    monkeypatch.setattr(
        market_data_indicators,
        "_fetch_ohlcv_for_indicators",
        AsyncMock(side_effect=fake_fetch_ohlcv),
    )
    ticker_mock = AsyncMock(return_value={"KRW-BTC": 150.0, "KRW-ETH": 260.0})
    monkeypatch.setattr(upbit_service, "fetch_multiple_current_prices", ticker_mock)

    result = await market_data_indicators.compute_crypto_realtime_rsi_map(
        ["KRW-BTC", "KRW-ETH"]
    )

    assert set(result.keys()) == {"KRW-BTC", "KRW-ETH"}
    ticker_mock.assert_awaited_once_with(["KRW-BTC", "KRW-ETH"], use_cache=True)


@pytest.mark.asyncio
async def test_compute_crypto_realtime_rsi_map_uses_ticker_override_on_last_close(
    monkeypatch,
):
    close = pd.Series([100.0 + i for i in range(40)])
    df = pd.DataFrame({"close": close})

    monkeypatch.setattr(
        market_data_indicators,
        "_fetch_ohlcv_for_indicators",
        AsyncMock(return_value=df),
    )
    monkeypatch.setattr(
        upbit_service,
        "fetch_multiple_current_prices",
        AsyncMock(return_value={"KRW-BTC": 50.0}),
    )

    result = await market_data_indicators.compute_crypto_realtime_rsi_map(["KRW-BTC"])

    expected_close = df["close"].copy()
    expected_close.iloc[-1] = 50.0
    expected_rsi = market_data_indicators._calculate_rsi(expected_close).get("14")
    assert result["KRW-BTC"] == expected_rsi


@pytest.mark.asyncio
async def test_compute_crypto_realtime_rsi_map_allows_under_200_but_min_15(monkeypatch):
    close = pd.Series(
        [
            50.0,
            51.0,
            52.0,
            51.0,
            53.0,
            52.0,
            54.0,
            53.0,
            55.0,
            54.0,
            56.0,
            55.0,
            57.0,
            56.0,
            58.0,
        ]
    )
    df = pd.DataFrame({"close": close})

    monkeypatch.setattr(
        market_data_indicators,
        "_fetch_ohlcv_for_indicators",
        AsyncMock(return_value=df),
    )
    monkeypatch.setattr(
        upbit_service,
        "fetch_multiple_current_prices",
        AsyncMock(return_value={}),
    )

    result = await market_data_indicators.compute_crypto_realtime_rsi_map(["KRW-NEW"])
    assert result["KRW-NEW"] is not None


@pytest.mark.asyncio
async def test_compute_crypto_realtime_rsi_map_returns_none_when_less_than_15_valid(
    monkeypatch,
):
    close = pd.Series([np.nan] * 6 + [100.0 + i for i in range(14)])
    df = pd.DataFrame({"close": close})

    monkeypatch.setattr(
        market_data_indicators,
        "_fetch_ohlcv_for_indicators",
        AsyncMock(return_value=df),
    )
    monkeypatch.setattr(
        upbit_service,
        "fetch_multiple_current_prices",
        AsyncMock(return_value={"KRW-NEW": 200.0}),
    )

    result = await market_data_indicators.compute_crypto_realtime_rsi_map(["KRW-NEW"])
    assert result["KRW-NEW"] is None


@pytest.mark.unit
def test_calculate_volume_profile_distributes_volume_proportionally():
    df = pd.DataFrame(
        [
            {
                "low": 0.0,
                "high": 10.0,
                "volume": 100.0,
            }
        ]
    )

    result = market_data_indicators._calculate_volume_profile(
        df, bins=2, value_area_ratio=0.70
    )

    assert result["price_range"] == {"low": 0, "high": 10}
    assert result["poc"]["volume"] == 50
    assert result["profile"][0]["volume"] == 50
    assert result["profile"][1]["volume"] == 50
    assert result["profile"][0]["volume_pct"] == 50
    assert result["profile"][1]["volume_pct"] == 50


@pytest.mark.unit
def test_calculate_volume_profile_ignores_rows_with_nan_values():
    df = pd.DataFrame(
        [
            {"low": 0.0, "high": 10.0, "volume": 100.0},
            {"low": np.nan, "high": 12.0, "volume": 40.0},
            {"low": 1.0, "high": np.nan, "volume": 40.0},
            {"low": 2.0, "high": 8.0, "volume": np.nan},
        ]
    )

    result = market_data_indicators._calculate_volume_profile(
        df, bins=2, value_area_ratio=0.70
    )

    assert result["price_range"] == {"low": 0, "high": 10}
    assert sum(level["volume"] for level in result["profile"]) == 100
    assert result["poc"]["volume"] == 50


@pytest.mark.asyncio
async def test_get_support_resistance_clusters_levels(monkeypatch):
    tools = build_tools()

    base_df = pd.DataFrame(
        [
            {
                "date": "2026-02-01",
                "high": 120.0,
                "low": 80.0,
                "close": 100.0,
                "volume": 1000,
            }
        ]
    )

    _patch_runtime_attr(
        monkeypatch,
        "_fetch_ohlcv_for_indicators",
        AsyncMock(return_value=base_df[["date", "high", "low", "close"]]),
    )
    _patch_runtime_attr(
        monkeypatch,
        "_fetch_ohlcv_for_volume_profile",
        AsyncMock(return_value=base_df),
    )
    _patch_runtime_attr(
        monkeypatch,
        "_calculate_fibonacci",
        lambda df, current_price, market_type=None: {
            "swing_high": {"price": 120.0, "date": "2026-02-01"},
            "swing_low": {"price": 80.0, "date": "2026-01-01"},
            "trend": "retracement_from_high",
            "current_price": 100.0,
            "levels": {"0.382": 110.0, "0.618": 95.0, "0.786": 89.0},
            "nearest_support": {"level": "0.618", "price": 95.0},
            "nearest_resistance": {"level": "0.382", "price": 110.0},
        },
    )
    _patch_runtime_attr(
        monkeypatch,
        "_calculate_volume_profile",
        lambda df, bins, value_area_ratio=0.70: {
            "price_range": {"low": 80.0, "high": 120.0},
            "poc": {"price": 90.0, "volume": 5000.0},
            "value_area": {"high": 111.0, "low": 89.0, "volume_pct": 70.0},
            "profile": [],
        },
    )
    _patch_runtime_attr(
        monkeypatch,
        "_compute_indicators",
        lambda df, indicators, market_type=None: {
            "bollinger": {"upper": 111.0, "middle": 100.0, "lower": 90.0}
        },
    )

    result = await tools["get_support_resistance"]("KRW-BTC")

    assert result["symbol"] == "KRW-BTC"
    assert result["current_price"] == pytest.approx(100.0)
    assert result["supports"]
    assert result["resistances"]
    # ROB-541: standalone get_support_resistance must stay unchanged — the
    # intraday live-price recompute is analyze-only and never annotates this
    # shared tool's output.
    assert "distance_basis" not in result
    assert "distance_basis_price" not in result

    strong_supports = [s for s in result["supports"] if s["strength"] == "strong"]
    strong_resistances = [r for r in result["resistances"] if r["strength"] == "strong"]
    assert strong_supports
    assert strong_resistances
    assert "volume_poc" in strong_supports[0]["sources"]

    # Verify distance_pct is present and correctly calculated
    for s in result["supports"]:
        assert "distance_pct" in s
        expected = round((s["price"] - 100.0) / 100.0 * 100, 2)
        assert s["distance_pct"] == expected
        assert s["distance_pct"] < 0  # supports are below current price
    for r in result["resistances"]:
        assert "distance_pct" in r
        expected = round((r["price"] - 100.0) / 100.0 * 100, 2)
        assert r["distance_pct"] == expected
        assert r["distance_pct"] > 0  # resistances are above current price


@pytest.mark.asyncio
async def test_get_support_resistance_uses_single_ohlcv_fetch(monkeypatch):
    """Verify get_support_resistance fetches OHLCV only once (not twice)."""
    from app.mcp_server.tooling.fundamentals import _support_resistance

    tools = build_tools()
    fetch_calls = []

    async def mock_fetch_ohlcv(symbol, market_type, count):
        fetch_calls.append((symbol, market_type, count))
        return pd.DataFrame(
            {
                "date": pd.date_range("2024-01-01", periods=60, freq="D"),
                "open": [100.0] * 60,
                "high": [105.0] * 60,
                "low": [95.0] * 60,
                "close": [102.0] * 60,
                "volume": [1000] * 60,
            }
        )

    # Patch in the support_resistance submodule where the import lives
    monkeypatch.setattr(
        _support_resistance,
        "_fetch_ohlcv_for_indicators",
        mock_fetch_ohlcv,
    )

    result = await tools["get_support_resistance"]("AAPL", market="us")

    # Should only fetch once, not twice
    assert len(fetch_calls) == 1
    assert fetch_calls[0][0] == "AAPL"
    assert result["symbol"] == "AAPL"


# ---------------------------------------------------------------------------
# KR OHLCV cache integration tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fetch_ohlcv_for_indicators_kr_warm_cache_avoids_kis_call(monkeypatch):
    """When DB has fresh, sufficient rows, KIS raw fetcher should NOT be called."""
    from datetime import UTC, datetime, timedelta
    from unittest.mock import patch

    from app.services.daily_candles.repository import DailyCandleRow

    today = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)
    cached_rows = [
        DailyCandleRow(
            time_utc=today - timedelta(days=i),
            symbol="005930",
            partition="KRX",
            open=70000.0,
            high=71000.0,
            low=69500.0,
            close=70500.0,
            adj_close=None,
            volume=1000.0,
            value=70500000.0,
            source="kis",
        )
        for i in range(250)
    ]

    with (
        patch(
            "app.services.daily_candles.repository.DailyCandlesRepository.fetch_recent",
            new=AsyncMock(return_value=list(reversed(cached_rows))),
        ),
        patch(
            "app.mcp_server.tooling.market_data_indicators._cache_is_fresh_equity",
            return_value=True,
        ),
        patch(
            "app.services.daily_candles.kis_daily_fetcher.fetch_kr_daily_unclamped",
            new=AsyncMock(),
        ) as mock_kis,
    ):
        result = await market_data_indicators._fetch_ohlcv_for_indicators(
            "005930", "equity_kr", count=250
        )

    assert len(result) == 250
    mock_kis.assert_not_awaited()  # KIS should not be called when DB cache is warm


@pytest.mark.asyncio
async def test_fetch_ohlcv_for_indicators_crypto_unaffected_by_cache(monkeypatch):
    """Crypto path should NOT call KIS; it uses Upbit exclusively."""
    from unittest.mock import patch

    rows = 50
    dates = pd.date_range("2024-01-01", periods=rows, freq="D")

    upbit_df = pd.DataFrame(
        {
            "date": dates,
            "open": [100.0] * rows,
            "high": [110.0] * rows,
            "low": [90.0] * rows,
            "close": [105.0] * rows,
            "volume": [1000.0] * rows,
            "value": [105000.0] * rows,
        }
    )

    with (
        patch(
            "app.services.daily_candles.repository.DailyCandlesRepository.fetch_recent",
            new=AsyncMock(return_value=[]),
        ),
        patch(
            "app.services.daily_candles.repository.DailyCandlesRepository.upsert_rows",
            new=AsyncMock(return_value=rows),
        ),
        patch(
            "app.services.brokers.upbit.client.fetch_ohlcv",
            new=AsyncMock(return_value=upbit_df),
        ),
        patch(
            "app.services.daily_candles.kis_daily_fetcher.fetch_kr_daily_unclamped",
            new=AsyncMock(),
        ) as mock_kis,
    ):
        result = await market_data_indicators._fetch_ohlcv_for_indicators(
            "KRW-BTC", "crypto", count=rows
        )

    mock_kis.assert_not_awaited()  # Crypto path should never touch KIS
    assert len(result) == rows


@pytest.mark.asyncio
async def test_fetch_ohlcv_for_volume_profile_kr_warm_cache_avoids_kis_call(
    monkeypatch,
):
    """Volume profile warm cache path should NOT call KIS."""
    service_df = _single_row_df()
    kis_called = False

    class DummyKISClient:
        async def inquire_daily_itemchartprice(self, **kwargs):
            nonlocal kis_called
            kis_called = True
            return service_df

    async def mock_get_candles(symbol, count, period, raw_fetcher, route=None):
        return service_df

    monkeypatch.setattr(market_data_indicators, "KISClient", DummyKISClient)
    monkeypatch.setattr(
        market_data_indicators.kis_ohlcv_cache, "get_candles", mock_get_candles
    )

    result = await market_data_indicators._fetch_ohlcv_for_volume_profile(
        "005930", "equity_kr", period_days=60
    )

    assert len(result) == 1
    assert not kis_called, "KIS should not be called when cache is warm"


# ---------------------------------------------------------------------------
# ROB-365 bug 1: US live-price convergence (get_indicators / get_support_resistance)
# ---------------------------------------------------------------------------


def _flat_us_ohlcv(close_value: float, rows: int = 80) -> pd.DataFrame:
    close = pd.Series([close_value] * rows)
    return pd.DataFrame(
        {
            "close": close,
            "high": close + 1.5,
            "low": close - 1.5,
            "volume": pd.Series([1000.0] * rows),
        }
    )


@pytest.mark.asyncio
async def test_get_indicators_us_uses_live_price_not_prev_close(monkeypatch):
    """US get_indicators must report the live last price, not the OHLCV prev close (ROB-365 bug 1)."""
    tools = build_tools()

    # OHLCV last close = 143.31 (yesterday's close, the stale value the bug returns)
    _patch_runtime_attr(
        monkeypatch,
        "_fetch_ohlcv_for_indicators",
        AsyncMock(return_value=_flat_us_ohlcv(143.31)),
    )
    # Live intraday last price = 157.24 (Naver/KIS live at observation time)
    monkeypatch.setattr(
        yahoo_service,
        "fetch_fast_info",
        AsyncMock(
            return_value={
                "symbol": "PLTR",
                "close": 157.24,
                "previous_close": 143.34,
                "open": 144.0,
                "high": 158.0,
                "low": 143.0,
                "volume": 123,
            }
        ),
    )

    result = await tools["get_indicators"]("PLTR", indicators=["rsi"], market="us")

    assert "error" not in result
    assert result["price"] == pytest.approx(157.24)
    assert result["current_price_source"] == "yahoo_live"
    assert result["current_price_stale"] is False


@pytest.mark.asyncio
async def test_get_indicators_us_degrades_to_close_with_stale_flag(monkeypatch):
    """When the live US source is unreachable, fall back to the OHLCV close with a stale flag (ROB-365 bug 1)."""
    tools = build_tools()

    _patch_runtime_attr(
        monkeypatch,
        "_fetch_ohlcv_for_indicators",
        AsyncMock(return_value=_flat_us_ohlcv(143.31)),
    )
    # Mirror the observed bug-2 failure: Yahoo raises 'NoneType' object is not subscriptable
    monkeypatch.setattr(
        yahoo_service,
        "fetch_fast_info",
        AsyncMock(side_effect=RuntimeError("'NoneType' object is not subscriptable")),
    )

    result = await tools["get_indicators"]("PLTR", indicators=["rsi"], market="us")

    assert "error" not in result  # graceful degradation, never crash
    assert result["price"] == pytest.approx(143.31)
    assert result["current_price_source"] == "ohlcv_close"
    assert result["current_price_stale"] is True


@pytest.mark.asyncio
async def test_get_support_resistance_us_positions_levels_against_live_price(
    monkeypatch,
):
    """US get_support_resistance must position levels against the live price, not the OHLCV close (ROB-365 bug 1)."""
    from app.mcp_server.tooling.fundamentals import _support_resistance

    tools = build_tools()

    async def mock_fetch_ohlcv(symbol, market_type, count):
        return pd.DataFrame(
            {
                "date": pd.date_range("2024-01-01", periods=60, freq="D"),
                "open": [100.0] * 60,
                "high": [105.0] * 60,
                "low": [95.0] * 60,
                "close": [102.0] * 60,
                "volume": [1000] * 60,
            }
        )

    monkeypatch.setattr(
        _support_resistance, "_fetch_ohlcv_for_indicators", mock_fetch_ohlcv
    )
    monkeypatch.setattr(
        yahoo_service,
        "fetch_fast_info",
        AsyncMock(
            return_value={
                "symbol": "AAPL",
                "close": 150.0,
                "previous_close": 102.0,
                "open": 101.0,
                "high": 151.0,
                "low": 100.0,
                "volume": 1,
            }
        ),
    )

    result = await tools["get_support_resistance"]("AAPL", market="us")

    assert result["current_price"] == pytest.approx(150.0)
    assert result["current_price_source"] == "yahoo_live"


@pytest.mark.asyncio
async def test_portfolio_get_indicators_impl_us_uses_live_price(monkeypatch):
    """The analyze-path indicators impl (portfolio_holdings) must report the live US price (ROB-365 bug 1)."""
    monkeypatch.setattr(
        portfolio_holdings,
        "_fetch_ohlcv_for_indicators",
        AsyncMock(return_value=_flat_us_ohlcv(143.31)),
    )
    monkeypatch.setattr(
        yahoo_service,
        "fetch_fast_info",
        AsyncMock(
            return_value={
                "symbol": "PLTR",
                "close": 157.24,
                "previous_close": 143.34,
                "open": 144.0,
                "high": 158.0,
                "low": 143.0,
                "volume": 1,
            }
        ),
    )

    result = await portfolio_holdings._get_indicators_impl("PLTR", ["rsi"], market="us")

    assert "error" not in result
    assert result["price"] == pytest.approx(157.24)
    assert result["current_price_source"] == "yahoo_live"
    assert result["current_price_stale"] is False
