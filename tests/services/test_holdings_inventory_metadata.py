"""Exercise the HTTP inventory projection without external providers."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest

from app.mcp_server.tooling import portfolio_holdings as holdings
from app.mcp_server.tooling.portfolio_helpers import position_to_output
from app.models.manual_holdings import MarketType
from app.services.trading_holdings_source import HoldingsKey, read_holdings_source

pytestmark = [pytest.mark.asyncio, pytest.mark.unit]


@pytest.fixture
def manual(monkeypatch):
    service = AsyncMock()
    monkeypatch.setattr(holdings, "AsyncSessionLocal", MagicMock())
    monkeypatch.setattr(holdings, "ManualHoldingsService", lambda db: service)

    def set_position(ticker, market):
        service.get_holdings_by_user.return_value = [
            SimpleNamespace(
                ticker=ticker,
                market_type=market,
                quantity=1,
                avg_price=100,
                display_name=ticker,
                broker_account=SimpleNamespace(broker_type="toss", account_name="기본"),
            )
        ]

    return set_position


@pytest.mark.parametrize(
    "ticker,expected",
    [
        ("KRW-ETH", "KRW"),
        ("btc-eth", "BTC"),
        ("USDT-ETH", "USDT"),
        ("ETH", "KRW"),
        ("XYZ-ETH", "KRW"),
    ],
)
async def test_manual_currency(monkeypatch, manual, ticker, expected):
    manual(ticker, MarketType.CRYPTO)
    monkeypatch.setattr(
        holdings, "get_active_upbit_markets", AsyncMock(return_value=set())
    )
    inventory = await read_holdings_source(HoldingsKey("manual", "crypto"))
    assert inventory.positions[0]["currency"] == expected


@pytest.mark.parametrize(
    "fields,expected",
    [
        ({"avg_buy_price": "0"}, None),
        ({}, None),
        ({"avg_buy_price": "17.5"}, "17.5"),
    ],
)
async def test_upbit_average_cost(monkeypatch, fields, expected):
    coin = {"currency": "ETH", "balance": "1", **fields}
    monkeypatch.setattr(
        holdings.upbit_service, "fetch_my_coins", AsyncMock(return_value=[coin])
    )
    monkeypatch.setattr(
        holdings, "get_upbit_korean_name_by_coin", AsyncMock(return_value="이더리움")
    )
    monkeypatch.setattr(
        holdings, "get_active_upbit_markets", AsyncMock(return_value=set())
    )
    inventory = await read_holdings_source(HoldingsKey("upbit", "crypto"))
    assert inventory.positions[0]["average_cost"] == expected
    rows, errors = await holdings._collect_upbit_positions("crypto")
    assert not errors
    assert rows[0]["avg_buy_price"] == float(expected or 0)


@pytest.mark.parametrize(
    "source,dated", [("kis", True), ("db", True), ("kis", False), ("db", False)]
)
async def test_kr_quote_origin(monkeypatch, manual, source, dated):
    manual("005930", MarketType.KR)
    stamp = "2026-11-23T00:00:00+09:00"
    bar = {"close": 125}
    quote = {"price": 126, "source": "kis"}
    if dated:
        bar["date"] = "2026-11-23"
        quote["price_as_of"] = "2026-11-24T13:37:00+09:00"
    cached = pd.DataFrame([bar]) if source == "db" else None
    monkeypatch.setattr(holdings, "cache_first_kr", AsyncMock(return_value=cached))
    fetch = AsyncMock(return_value=quote)
    monkeypatch.setattr(holdings, "_fetch_quote_equity_kr", fetch)
    inventory = await read_holdings_source(HoldingsKey("manual", "kr"))
    (row,) = inventory.positions
    assert row["current_price"] == ("125.0" if source == "db" else "126.0")
    expected = stamp if source == "db" and dated else quote.get("price_as_of")
    assert row["price_as_of"] == expected
    assert fetch.await_count == int(source == "kis")

    positions, errors = await holdings._collect_manual_positions(
        user_id=1, market_filter="equity_kr"
    )
    assert not errors
    (position,) = positions
    prices, errors, _, metadata = await holdings._fetch_price_map_for_positions(
        positions
    )
    assert not errors
    key = ("equity_kr", "005930")
    before = position_to_output(position)
    holdings._apply_price_refresh(position, prices[key], metadata.get(key))
    output = position_to_output(position)
    assert output.keys() - before.keys() == {"price_asof", "price_source"}
    assert (output["price_source"], output["price_asof"]) == (source, expected)
