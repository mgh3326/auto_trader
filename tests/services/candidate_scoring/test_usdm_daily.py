"""Pure checks for the Binance USD-M daily bar collector (hk 7584)."""

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.services.brokers.binance.usdm_daily_klines import (
    DAY_MS,
    parse_usdm_daily_klines,
    select_usdm_symbols,
    usdm_tradable_symbols,
)

NOW = datetime(2026, 11, 30, 12, tzinfo=UTC)
DAY0 = 1_763_251_200_000  # 2025-11-16 00:00 UTC, aligned to a UTC day


def _kline(day: int, *, close_offset: int = DAY_MS - 1) -> list[object]:
    open_ms = DAY0 + day * DAY_MS
    return [
        open_ms,
        "100.5",
        "110.0",
        "95.25",
        "105.0",
        "12.5",
        open_ms + close_offset,
        "1312.5",
        7,
        "6.0",
        "630.0",
        "0",
    ]


def test_closed_daily_bars_keep_quote_volume_and_drop_in_progress_bar():
    # The third row closes after NOW, so it is the in-progress bar and dropped.
    rows = [_kline(0), _kline(1), _kline(2, close_offset=DAY_MS * 400)]
    bars = parse_usdm_daily_klines("BTCUSDT", "BTC", rows, NOW)
    assert [bar.open_time.day for bar in bars] == [16, 17]
    first = bars[0]
    assert first.symbol == "BTCUSDT"
    assert first.base_asset == "BTC"
    assert first.close == Decimal("105.0")
    assert first.base_volume == Decimal("12.5")
    # Index 7 is the quote-asset volume, the turnover the scorer reads.
    assert first.quote_volume == Decimal("1312.5")


@pytest.mark.parametrize(
    "rows",
    [
        "not-a-list",
        [["x", "1", "1", "1", "1", "1", 0, "1"]],
        [_kline(0)[:5]],
        [[DAY0 + 1, "1", "1", "1", "1", "1", DAY0 + 2, "1"]],
        [_kline(0)[:1] + ["nan"] + _kline(0)[2:]],
        [_kline(0)[:1] + ["-1"] + _kline(0)[2:]],
    ],
)
def test_malformed_klines_fail_instead_of_storing_a_short_series(rows):
    with pytest.raises(ValueError):
        parse_usdm_daily_klines("BTCUSDT", "BTC", rows, NOW)


def test_exchange_info_keeps_only_trading_usdt_perpetuals():
    payload = {
        "symbols": [
            {
                "symbol": "BTCUSDT",
                "baseAsset": "BTC",
                "quoteAsset": "USDT",
                "contractType": "PERPETUAL",
                "status": "TRADING",
            },
            {
                "symbol": "OLDUSDT",
                "baseAsset": "OLD",
                "quoteAsset": "USDT",
                "contractType": "PERPETUAL",
                "status": "BREAK",
            },
            {
                "symbol": "BTCUSDT_260327",
                "baseAsset": "BTC",
                "quoteAsset": "USDT",
                "contractType": "CURRENT_QUARTER",
                "status": "TRADING",
            },
            {
                "symbol": "ETHBUSD",
                "baseAsset": "ETH",
                "quoteAsset": "BUSD",
                "contractType": "PERPETUAL",
                "status": "TRADING",
            },
        ]
    }
    assert usdm_tradable_symbols(payload) == {"BTCUSDT": "BTC"}
    with pytest.raises(ValueError):
        usdm_tradable_symbols({"symbols": "nope"})


def test_symbol_selection_orders_by_quote_volume_then_name():
    tradable = {"AAAUSDT": "AAA", "BBBUSDT": "BBB", "CCCUSDT": "CCC"}
    volumes = {"BBBUSDT": Decimal(5), "CCCUSDT": Decimal(9)}
    assert select_usdm_symbols(tradable, volumes, max_symbols=2) == [
        "CCCUSDT",
        "BBBUSDT",
    ]
    assert select_usdm_symbols(tradable, volumes, max_symbols=3) == [
        "CCCUSDT",
        "BBBUSDT",
        "AAAUSDT",
    ]
    with pytest.raises(ValueError):
        select_usdm_symbols(tradable, volumes, max_symbols=0)
