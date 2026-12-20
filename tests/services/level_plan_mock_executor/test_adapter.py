"""Binance spot demo limit adapter over a fake demo client (hk 8211)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal as D
from types import SimpleNamespace

import httpx
import pytest

from app.services.level_plan_mock_executor import adapter as adapter_module
from app.services.level_plan_mock_executor.adapter import (
    BinanceSpotLimitAdapter,
    VenueRules,
    tick_size,
)
from app.services.mock_strategy.crypto_brokers import BinanceCryptoDemo
from app.services.mock_strategy.crypto_orders import MarketRules

pytestmark = pytest.mark.unit

CID = "lpm-e0-abcdefabcdefabcdefabcd"
INFO = {
    "symbol": "ETHUSDT",
    "status": "TRADING",
    "quoteAsset": "USDT",
    "filters": [
        {"filterType": "PRICE_FILTER", "tickSize": "0.01000000"},
        {
            "filterType": "LOT_SIZE",
            "minQty": "0.00010000",
            "maxQty": "9000",
            "stepSize": "0.00010000",
        },
        {"filterType": "NOTIONAL", "minNotional": "5.00000000"},
    ],
}


def order_body(*, status="NEW", executed="0", quote="0", side="BUY", **over):
    return {
        "symbol": "ETHUSDT",
        "orderId": 77,
        "clientOrderId": CID,
        "price": "100.00000000",
        "origQty": "2.00000000",
        "executedQty": executed,
        "cummulativeQuoteQty": quote,
        "status": status,
        "type": "LIMIT",
        "side": side,
        **over,
    }


class FakeClient:
    credential_fingerprint = "fp-1"

    def __init__(self, body=None):
        self.body = body or order_body()
        self.submitted = []
        self.cancelled = []
        self.trades = []

    async def get_symbol_info(self, *, symbol):
        return INFO

    async def get_book_ticker(self, *, symbol):
        return {
            "symbol": symbol,
            "bidPrice": "99.50",
            "bidQty": "12.5",
            "askPrice": "99.60",
            "askQty": "3",
        }

    async def submit_order(self, **kwargs):
        self.submitted.append(kwargs)
        return SimpleNamespace(raw_response_redacted=self.body)

    async def cancel_order(self, **kwargs):
        self.cancelled.append(kwargs)

    async def get_order_status(self, **kwargs):
        return self.body

    async def get_order_trades(self, **kwargs):
        return self.trades

    async def get_asset_balance(self, *, asset):
        return SimpleNamespace(free=D("7"), locked=D("0"))

    async def aclose(self):
        return None


@pytest.fixture
def gates(monkeypatch):
    monkeypatch.setenv("MOCK_STRATEGY_ENABLED", "true")
    monkeypatch.setenv("BINANCE_SPOT_DEMO_ENABLED", "true")


def make(body=None):
    client = FakeClient(body)
    demo = BinanceCryptoDemo(client, futures=False, expected_fingerprint="fp-1")
    when = datetime(2026, 12, 3, 12, tzinfo=UTC)
    return BinanceSpotLimitAdapter(demo, clock=lambda: when), client, when


def test_futures_demo_is_refused():
    client = FakeClient()
    demo = BinanceCryptoDemo(client, futures=True, expected_fingerprint="fp-1")
    with pytest.raises(ValueError, match="spot"):
        BinanceSpotLimitAdapter(demo)


@pytest.mark.asyncio
async def test_rules_and_tick_rounding_never_cross_the_limit():
    adapter, _, _ = make()
    rules = await adapter.rules("ETHUSDT")
    assert rules.tick == D("0.01")
    assert rules.market.step == D("0.0001")
    assert rules.price_down(D("100.019")) == D("100.01")
    assert rules.price_up(D("109.991")) == D("110")
    assert rules.price_up(D("110")) == D("110")
    assert tick_size(INFO) == D("0.01")
    with pytest.raises(ValueError, match="tick"):
        tick_size({"filters": []})
    assert isinstance(rules, VenueRules) and isinstance(rules.market, MarketRules)


@pytest.mark.asyncio
async def test_quote_stamps_our_receipt_time_and_top_of_book_size():
    adapter, _, when = make()
    quote = await adapter.quote("ETHUSDT")
    assert quote.observed_at == when
    assert (quote.best_bid, quote.best_ask, quote.bid_depth) == (
        D("99.50"),
        D("99.60"),
        D("12.5"),
    )
    assert (quote.session, quote.venue) == ("crypto_24h", "BINANCE")


@pytest.mark.asyncio
async def test_place_limit_sends_a_gtc_limit_with_clean_decimals(gates):
    adapter, client, _ = make()
    evidence = await adapter.place_limit(
        symbol="ETHUSDT",
        side="buy",
        qty=D("2.0000"),
        price=D("100.00"),
        client_order_id=CID,
        confirm=True,
    )
    (sent,) = client.submitted
    assert sent["order_type"] == "LIMIT" and sent["time_in_force"] == "GTC"
    assert sent["side"] == "BUY" and sent["confirm"] is True
    assert (sent["qty"], sent["price"]) == (D("2"), D("100"))
    assert evidence.status == "NEW" and not evidence.terminal
    assert evidence.filled_qty == 0 and evidence.price is None


@pytest.mark.asyncio
async def test_filled_buy_reports_the_commission_net_quantity(gates):
    body = order_body(status="FILLED", executed="2.00000000", quote="199.80000000")
    adapter, client, _ = make(body)
    client.trades = [
        {
            "symbol": "ETHUSDT",
            "orderId": 77,
            "isBuyer": True,
            "qty": "2.00000000",
            "commission": "0.00200000",
            "commissionAsset": "ETH",
        }
    ]
    evidence = await adapter.place_limit(
        symbol="ETHUSDT",
        side="buy",
        qty=D("2"),
        price=D("100"),
        client_order_id=CID,
        confirm=True,
    )
    assert evidence.terminal and evidence.filled_qty == D("2")
    assert evidence.price == D("99.9")  # cummulativeQuoteQty / executedQty
    assert evidence.held_qty == D("1.998")


@pytest.mark.asyncio
async def test_a_trade_coverage_gap_is_an_error_not_a_guess(gates):
    body = order_body(status="FILLED", executed="2.00000000", quote="200")
    adapter, client, _ = make(body)
    client.trades = [
        {
            "symbol": "ETHUSDT",
            "orderId": 77,
            "isBuyer": True,
            "qty": "1.00000000",
            "commission": "0",
            "commissionAsset": "ETH",
        }
    ]
    with pytest.raises(ValueError, match="coverage"):
        await adapter.evidence(
            symbol="ETHUSDT",
            side="buy",
            qty=D("2"),
            price=D("100"),
            client_order_id=CID,
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "override",
    [
        {"clientOrderId": "someone-else"},
        {"side": "SELL"},
        {"type": "MARKET"},
        {"symbol": "BTCUSDT"},
        {"price": "101.00000000"},
        {"origQty": "3.00000000"},
        {"executedQty": "5.00000000"},
    ],
)
async def test_evidence_must_match_the_journaled_leg(override):
    adapter, _, _ = make(order_body(**override))
    with pytest.raises(ValueError):
        await adapter.evidence(
            symbol="ETHUSDT",
            side="buy",
            qty=D("2"),
            price=D("100"),
            client_order_id=CID,
        )


@pytest.mark.asyncio
async def test_orders_and_cancels_need_the_venue_gates(monkeypatch):
    monkeypatch.delenv("BINANCE_SPOT_DEMO_ENABLED", raising=False)
    monkeypatch.delenv("MOCK_STRATEGY_ENABLED", raising=False)
    adapter, client, _ = make()
    with pytest.raises(ValueError):
        await adapter.place_limit(
            symbol="ETHUSDT",
            side="buy",
            qty=D("2"),
            price=D("100"),
            client_order_id=CID,
            confirm=True,
        )
    with pytest.raises(ValueError):
        await adapter.cancel(symbol="ETHUSDT", client_order_id=CID, confirm=True)
    assert client.submitted == [] and client.cancelled == []


@pytest.mark.asyncio
async def test_cancel_and_balance_pass_through(gates):
    adapter, client, _ = make()
    await adapter.cancel(symbol="ETHUSDT", client_order_id=CID, confirm=True)
    assert client.cancelled == [
        {"symbol": "ETHUSDT", "client_order_id": CID, "confirm": True}
    ]
    assert await adapter.free_balance("USDT") == D("7")


def test_module_exposes_the_builder():
    assert callable(adapter_module.build_binance_spot_adapter)


@pytest.mark.asyncio
async def test_stop_evidence_uses_earliest_verified_binance_trade_time(gates):
    cid = CID.replace("lpm-e", "lpm-s")
    adapter, client, _ = make(
        order_body(
            status="FILLED", executed="2", quote="200", side="SELL", clientOrderId=cid
        )
    )
    client.trades = [
        {
            "symbol": "ETHUSDT",
            "orderId": 77,
            "isBuyer": False,
            "qty": "1",
            "id": 2,
            "time": 1796301000000,
        },
        {
            "symbol": "ETHUSDT",
            "orderId": 77,
            "isBuyer": False,
            "qty": "1",
            "id": 1,
            "time": 1796300000000,
        },
    ]
    options = {
        "symbol": "ETHUSDT",
        "side": "sell",
        "qty": D("2"),
        "price": D("100"),
        "client_order_id": cid,
    }
    evidence = await adapter.evidence(**options)
    assert evidence.first_fill_at == datetime.fromtimestamp(1796300000, UTC)
    client.trades.pop()
    evidence = await adapter.evidence(**options)
    assert evidence.filled_qty == D("2")
    assert getattr(evidence, "first_fill_at", None) is None


@pytest.mark.asyncio
async def test_binance_stop_rate_limit_returns_the_proven_fill(gates, monkeypatch):
    cid = CID.replace("lpm-e", "lpm-s")
    adapter, client, _ = make(
        order_body(
            status="FILLED", executed="2", quote="200", side="SELL", clientOrderId=cid
        )
    )

    async def throttled(**kwargs):
        httpx.Response(
            429, request=httpx.Request("GET", "https://example.invalid")
        ).raise_for_status()

    monkeypatch.setattr(client, "get_order_trades", throttled)
    evidence = await adapter.evidence(
        symbol="ETHUSDT", side="sell", qty=D("2"), price=D("100"), client_order_id=cid
    )
    assert evidence.filled_qty == D("2")
    assert evidence.stop_time_abort_status == 429
