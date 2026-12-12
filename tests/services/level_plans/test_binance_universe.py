import json
from pathlib import Path

import pytest

from app.services.brokers.binance.public_daily import select_usdt_spot_candidates

FIXTURES = Path(__file__).parents[2] / "fixtures" / "binance_demo"


def test_selects_top_trading_usdt_pairs_and_excludes_static_bases_and_leverage():
    ticker = json.loads((FIXTURES / "ticker_24hr.json").read_text())
    exchange_info = json.loads((FIXTURES / "exchange_info.json").read_text())

    candidates = select_usdt_spot_candidates(ticker, exchange_info, limit=3)

    assert [(row.symbol, str(row.quote_volume)) for row in candidates] == [
        ("ADAUSDT", "5000"),
        ("ETHUSDT", "5000"),
        ("BTCUSDT", "1000"),
    ]


def test_bad_ticker_quote_volume_is_rejected():
    with pytest.raises(ValueError, match="bad_binance_quote_volume"):
        select_usdt_spot_candidates(
            [{"symbol": "BTCUSDT", "quoteVolume": "NaN"}],
            {
                "symbols": [
                    {
                        "symbol": "BTCUSDT",
                        "status": "TRADING",
                        "baseAsset": "BTC",
                        "quoteAsset": "USDT",
                    }
                ]
            },
            limit=1,
        )


def test_explicitly_spot_disabled_symbol_cannot_consume_a_top_n_slot():
    ticker = json.loads((FIXTURES / "ticker_24hr.json").read_text())
    exchange_info = json.loads((FIXTURES / "exchange_info.json").read_text())

    candidates = select_usdt_spot_candidates(ticker, exchange_info, limit=1)

    assert [row.symbol for row in candidates] == ["ADAUSDT"]
