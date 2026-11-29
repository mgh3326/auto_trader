"""Offline fixtures for hk 7405.

Order and account fixtures follow Binance USD-M documentation:
https://developers.binance.com/docs/derivatives/usds-margined-futures/trade/rest-api/Query-Order
https://developers.binance.com/docs/derivatives/usds-margined-futures/trade/rest-api/Account-Trade-List
https://developers.binance.com/docs/derivatives/usds-margined-futures/account/rest-api/Get-Income-History
https://developers.binance.com/docs/derivatives/usds-margined-futures/market-data/rest-api/Symbol-Order-Book-Ticker
"""

import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import create_engine

from app.services.brokers.binance.demo.ledger.service import BinanceDemoLedgerService
from scripts import binance_usdm_demo_roundtrip as trip

CLOCK = 1_800_000_000_000
FILTERS = {
    "PRICE_FILTER": {"minPrice": "0.00001", "maxPrice": "10", "tickSize": "0.00001"},
    "LOT_SIZE": {"minQty": "1", "maxQty": "1000", "stepSize": "1"},
    "MIN_NOTIONAL": {"notional": "5"},
}


class Ledger:
    def __init__(self):
        self.rows = {}

    async def get_by_client_order_id(self, cid):
        return self.rows.get(cid)

    async def resolve_or_create_instrument(self, **kwargs):
        assert kwargs["venue_symbol"] == "DOGEUSDT"
        return 42

    async def reserve_root_planned(self, **kwargs):
        assert kwargs["global_open_root_cap"] == 1
        row = await self.record_planned(**kwargs)
        return SimpleNamespace(status="reserved", row=row)

    async def record_planned(self, **kwargs):
        row = SimpleNamespace(
            parent_client_order_id=None,
            lifecycle_state="planned",
            **{
                key: value
                for key, value in kwargs.items()
                if key != "parent_client_order_id"
            },
        )
        row.parent_client_order_id = kwargs.get("parent_client_order_id")
        assert row.client_order_id not in self.rows
        self.rows[row.client_order_id] = row
        return row

    def __getattr__(self, name):
        assert name.startswith("record_")

        async def transition(*, client_order_id, extra_metadata_merge=None, **kwargs):
            row = self.rows[client_order_id]
            row.lifecycle_state = name.removeprefix("record_")
            row.extra_metadata.update(extra_metadata_merge or {})

        return transition


class Broker:
    credential_fingerprint = "fake"

    def __init__(self, fills):
        self.fills = iter(fills)
        self.orders = {}
        self.trades = {}
        self.position = Decimal(0)
        self.open_order = False
        self.books = 0
        self.timeout = False
        self.queried = []
        self.funding_time = CLOCK + 60_000
        self.funding_row = None

    async def get_preparation_state(self, *, symbol):
        assert symbol == trip.SYMBOL
        return SimpleNamespace(
            position_amt=self.position, leverage=1, margin_type="isolated"
        )

    async def has_roundtrip_open_orders(self, *, symbol):
        assert symbol == trip.SYMBOL
        return self.open_order

    async def get_symbol_info(self, *, symbol):
        assert symbol == trip.SYMBOL
        return {
            "status": "TRADING",
            "quoteAsset": "USDT",
            "filters": [dict(data, filterType=kind) for kind, data in FILTERS.items()],
        }

    async def get_roundtrip_market_data(self, *, symbol, funding=False):
        assert symbol == trip.SYMBOL
        if funding:
            return {"symbol": symbol, "nextFundingTime": self.funding_time}
        self.books += 1
        return {
            "symbol": symbol,
            "bidPrice": "0.099",
            "askPrice": "0.100",
            "time": CLOCK,
        }

    async def submit_order(
        self,
        *,
        symbol,
        side,
        order_type,
        qty,
        price,
        time_in_force,
        client_order_id,
        reduce_only,
        position_side,
        confirm,
    ):
        assert (symbol, order_type, time_in_force, position_side, confirm) == (
            trip.SYMBOL,
            "LIMIT",
            "IOC",
            "BOTH",
            True,
        )
        assert client_order_id not in self.orders
        assert self.ledger.rows[client_order_id].lifecycle_state == "planned"
        assert self.session.commit.await_count > len(self.orders)
        filled = next(self.fills)
        if side == "SELL":
            assert reduce_only and qty == self.position
            assert price == Decimal("0.09881")
            self.position -= filled
        else:
            assert not reduce_only and qty == Decimal(51)
            assert price == Decimal("0.10020")
            self.position += filled
        broker_id = str(len(self.orders) + 1)
        body = {
            "clientOrderId": client_order_id,
            "symbol": symbol,
            "orderId": int(broker_id),
            "side": side,
            "type": "LIMIT",
            "timeInForce": "IOC",
            "reduceOnly": reduce_only,
            "positionSide": "BOTH",
            "origQty": str(qty),
            "price": str(price),
            "executedQty": str(filled),
            "avgPrice": str(price if filled else 0),
            "status": "FILLED" if filled == qty else "EXPIRED",
            "time": CLOCK,
            "updateTime": CLOCK + 1_000,
        }
        self.orders[client_order_id] = SimpleNamespace(
            broker_order_id=broker_id,
            status=body["status"],
            side=side,
            order_type="LIMIT",
            raw_response_redacted=body,
        )
        self.trades[broker_id] = (
            [
                {
                    "symbol": symbol,
                    "orderId": int(broker_id),
                    "id": int(broker_id),
                    "side": side,
                    "positionSide": "BOTH",
                    "qty": str(filled),
                    "commission": "0.01",
                    "commissionAsset": "USDT",
                    "realizedPnl": "-0.02" if reduce_only else "0",
                    "time": CLOCK + 1,
                }
            ]
            if filled
            else []
        )
        if self.timeout:
            self.timeout = False
            raise TimeoutError

    async def get_order(self, *, symbol, client_order_id):
        assert symbol == trip.SYMBOL
        self.queried.append(client_order_id)
        return self.orders[client_order_id]

    async def get_roundtrip_trades(self, *, symbol, order_id):
        assert symbol == trip.SYMBOL
        return self.trades[order_id]

    async def get_roundtrip_income(self, *, symbol, start_ms, end_ms, income_type):
        assert (symbol, start_ms, end_ms) == (trip.SYMBOL, CLOCK, CLOCK + 1_000)
        if income_type == "FUNDING_FEE":
            return [self.funding_row] if self.funding_row else []
        return [
            {
                "symbol": symbol,
                "incomeType": income_type,
                "asset": "USDT",
                "time": CLOCK + 1,
                "income": "-0.01" if income_type == "COMMISSION" else "-0.02",
                "tradeId": str(trade["id"]),
            }
            for trades in self.trades.values()
            for trade in trades
            if income_type == "COMMISSION" or trade["side"] == "SELL"
        ]


def exercise(monkeypatch, *fills):
    monkeypatch.setattr(trip, "ms_now", lambda: CLOCK)
    client = Broker(fills)
    flow = trip.Roundtrip(client, SimpleNamespace(commit=AsyncMock()))
    flow.ledger = Ledger()
    client.ledger = flow.ledger
    client.session = flow.session
    return flow, client


@pytest.mark.asyncio
async def test_partial_ioc_entry_exit_and_income(monkeypatch):
    flow, client = exercise(monkeypatch, 30, 15, 15)
    root = await flow.start(FILTERS)
    result = await flow.finish(root)
    assert list(client.orders) == [trip.ENTRY_ID, *trip.EXIT_IDS[:2]]
    assert client.books == 3
    orders = result["orders"]
    assert orders[trip.ENTRY_ID]["cancelled_qty"] == "21"
    assert orders[trip.EXIT_IDS[0]]["executed_qty"] == "15"
    assert orders[trip.EXIT_IDS[0]]["cancelled_qty"] == "15"
    assert orders[trip.EXIT_IDS[1]]["commission_income"][0]["income"] == "-0.01"
    assert orders[trip.EXIT_IDS[1]]["realized_pnl_income"][0]["income"] == "-0.02"
    assert result["funding_status"] == "funding_not_exercised"
    assert root.lifecycle_state == "reconciled"
    assert await flow.finish(root) == result


@pytest.mark.asyncio
async def test_timeout_after_post_is_recovered_by_client_id(monkeypatch):
    flow, client = exercise(monkeypatch, 30, 30)
    client.timeout = True
    with pytest.raises(TimeoutError):
        await flow.start(FILTERS)
    restarted = trip.Roundtrip(client, flow.session)
    restarted.ledger = flow.ledger
    root = await restarted.row(trip.ENTRY_ID)
    await restarted.finish(root)
    assert list(client.orders) == [trip.ENTRY_ID, trip.EXIT_IDS[0]]
    assert client.queried == [trip.ENTRY_ID, trip.EXIT_IDS[0]]


@pytest.mark.asyncio
async def test_missing_order_leaves_committed_claim_and_sends_nothing(monkeypatch):
    flow, client = exercise(monkeypatch, 30)
    root = await flow.start(FILTERS)
    client.orders.clear()
    with pytest.raises(KeyError):
        await flow.finish(root)
    assert root.lifecycle_state == "planned"
    assert client.queried == [trip.ENTRY_ID]
    assert not client.orders


@pytest.mark.asyncio
@pytest.mark.parametrize("amount, open_order", [(1, False), (0, True)])
async def test_entry_refuses_conflict(monkeypatch, amount, open_order):
    flow, client = exercise(monkeypatch, 30)
    client.position = Decimal(amount)
    client.open_order = open_order
    with pytest.raises(trip.EvidenceUnavailable):
        await flow.start(FILTERS)
    assert not client.orders
    assert not flow.ledger.rows


@pytest.mark.asyncio
async def test_exit_refuses_position_mismatch(monkeypatch):
    flow, client = exercise(monkeypatch, 30, 30)
    root = await flow.start(FILTERS)
    client.position = Decimal(29)
    with pytest.raises(trip.EvidenceUnavailable, match="disagrees"):
        await flow.finish(root)
    assert list(client.orders) == [trip.ENTRY_ID]


@pytest.mark.asyncio
async def test_exit_budget_survives_restart(monkeypatch):
    flow, client = exercise(monkeypatch, 30, 0, 0, 0)
    root = await flow.start(FILTERS)
    for _ in range(2):
        with pytest.raises(trip.EvidenceUnavailable, match="budget exhausted"):
            await flow.finish(root)
    assert list(client.orders) == [trip.ENTRY_ID, *trip.EXIT_IDS]
    assert client.position == 30


@pytest.mark.asyncio
async def test_funding_crossing_requires_an_income_row(monkeypatch):
    flow, client = exercise(monkeypatch, 30, 30)
    client.funding_time = CLOCK + 500
    root = await flow.start(FILTERS)
    with pytest.raises(trip.EvidenceUnavailable, match="Funding settlement crossed"):
        await flow.finish(root)
    client.funding_row = {
        "symbol": trip.SYMBOL,
        "incomeType": "FUNDING_FEE",
        "time": CLOCK + 500,
        "asset": "USDT",
        "income": "-0.01",
    }
    result = await flow.finish(root)
    assert result["funding_status"] == "funding_income_observed"
    assert result["funding_rows"] == [client.funding_row]


@pytest.mark.asyncio
async def test_legacy_count_preserves_four_trend_rows_and_ignores_exact_tag():
    # Execute the actual service's generated count query over a local in-memory
    # fixture. This does not start or connect to a database server.
    with create_engine("sqlite://").connect() as fixture:
        fixture.exec_driver_sql(
            "CREATE TABLE binance_demo_order_ledger "
            "(parent_client_order_id TEXT, lifecycle_state TEXT, metadata JSON)"
        )

        def insert(state, source, parent=None):
            fixture.exec_driver_sql(
                "INSERT INTO binance_demo_order_ledger VALUES (?, ?, ?)",
                (parent, state, json.dumps(source) if source is not None else None),
            )

        async def scalar(query):
            return fixture.execute(query).scalar_one()

        service = BinanceDemoLedgerService(SimpleNamespace(scalar=scalar))
        for _ in range(4):
            insert("filled", {"source": "trend-tsmom-v1"})
        for _ in range(6):
            insert("reconciled", {"source": "trend-tsmom-v1"})
        assert await service.count_open_lifecycles() == 4
        insert("planned", {"source": trip.ROUNDTRIP_TAG})
        assert await service.count_open_lifecycles() == 4
        assert await service._repo.count_open_root_lifecycles(roundtrip=True) == 1
        insert("planned", {"source": "rob-298-pr2-smoke"})
        insert("planned", None)
        insert("planned", {})
        insert("planned", {"source": trip.ROUNDTRIP_TAG + "-other"})
        insert("filled", {"source": trip.ROUNDTRIP_TAG}, parent=trip.ENTRY_ID)
        assert await service.count_open_lifecycles() == 8
        assert await service._repo.count_open_root_lifecycles(roundtrip=True) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled,confirm", [("TRUE", True), ("true", False)])
async def test_orders_require_both_gates(monkeypatch, enabled, confirm):
    monkeypatch.setenv("BINANCE_FUTURES_DEMO_ENABLED", enabled)
    monkeypatch.setattr(
        trip.BinanceFuturesDemoExecutionClient,
        "from_env",
        lambda: pytest.fail("gates must reject before constructing client"),
    )
    with pytest.raises(trip.EvidenceUnavailable):
        await trip.run("run", confirm)


@pytest.mark.asyncio
async def test_documented_reads_use_signed_demo_symbol_scope(monkeypatch):
    import httpx

    from app.services.brokers.binance.futures_demo import execution_client

    # Current All Algo Open Orders (USER_DATA)
    # https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/trade#current-all-algo-open-orders-user_data
    async def answer(request):
        assert request.url.host == trip.HOST
        assert request.method == "GET"
        assert request.url.params["symbol"] == trip.SYMBOL
        assert "signature" in request.url.params
        if request.url.path == "/fapi/v1/openOrders":
            return httpx.Response(200, json=[])
        if request.url.path == "/fapi/v1/openAlgoOrders":
            return httpx.Response(200, json=[{"symbol": trip.SYMBOL, "algoId": 88430}])
        if request.url.path == "/fapi/v1/userTrades":
            assert request.url.params["orderId"] == "1"
            return httpx.Response(
                200, json=[{"symbol": trip.SYMBOL, "orderId": 1, "id": 31}]
            )
        assert request.url.path == "/fapi/v1/income"
        assert request.url.params["incomeType"] == "COMMISSION"
        assert request.url.params["startTime"] == str(CLOCK)
        assert request.url.params["endTime"] == str(CLOCK + 1)
        return httpx.Response(
            200,
            json=[
                {
                    "symbol": trip.SYMBOL,
                    "incomeType": "COMMISSION",
                    "tradeId": "31",
                    "income": "-0.002",
                    "asset": "USDT",
                }
            ],
        )

    client = httpx.AsyncClient(
        base_url=f"https://{trip.HOST}",
        transport=httpx.MockTransport(answer),
    )
    monkeypatch.setattr(
        execution_client, "build_futures_demo_client", lambda **kwargs: client
    )
    broker = trip.BinanceFuturesDemoExecutionClient(api_key="fake", api_secret="fake")
    try:
        assert await broker.has_roundtrip_open_orders(symbol=trip.SYMBOL)
        trades = await broker.get_roundtrip_trades(symbol=trip.SYMBOL, order_id="1")
        income = await broker.get_roundtrip_income(
            symbol=trip.SYMBOL,
            start_ms=CLOCK,
            end_ms=CLOCK + 1,
            income_type="COMMISSION",
        )
        assert str(trades[0]["id"]) == income[0]["tradeId"]
    finally:
        await broker.aclose()


@pytest.mark.asyncio
async def test_exit_timeout_is_recovered_before_next_exit(monkeypatch):
    flow, client = exercise(monkeypatch, 30, 15, 15)
    root = await flow.start(FILTERS)
    client.timeout = True
    with pytest.raises(TimeoutError):
        await flow.finish(root)
    assert flow.ledger.rows[trip.EXIT_IDS[0]].lifecycle_state == "planned"
    result = await flow.finish(root)
    assert list(client.orders) == [trip.ENTRY_ID, *trip.EXIT_IDS[:2]]
    assert client.queried == [trip.ENTRY_ID, *trip.EXIT_IDS[:2]]
    assert result["outcome"] == "reconciled"


@pytest.mark.asyncio
async def test_zero_fill_entry_is_recorded_without_claiming_a_round_trip(monkeypatch):
    flow, client = exercise(monkeypatch, 0)
    root = await flow.start(FILTERS)
    result = await flow.finish(root)
    assert result["outcome"] == "entry_unfilled"
    assert result["orders"][trip.ENTRY_ID]["cancelled_qty"] == "51"
    assert list(client.orders) == [trip.ENTRY_ID]
