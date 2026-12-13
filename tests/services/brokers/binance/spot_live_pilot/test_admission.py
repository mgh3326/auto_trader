"""Placement uses the real client with a counted fake exchange and journal."""

import asyncio
import hashlib
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from urllib.parse import parse_qs

import httpx
import pytest

from app.services.brokers.binance.spot_live_pilot import client as client_module
from app.services.brokers.binance.spot_live_pilot.admission import Admission
from app.services.brokers.binance.spot_live_pilot.client import SpotClient
from app.services.brokers.binance.spot_live_pilot.filters import FilterError
from app.services.brokers.binance.spot_live_pilot.guards import Book, Refused
from app.services.brokers.binance.spot_live_pilot.journal import (
    FenceRefused,
    OrderClaim,
    claim_key,
)
from app.services.brokers.binance.spot_live_pilot.operations import (
    Confirmation,
    OperationRefused,
    PilotOperations,
)

pytestmark = pytest.mark.asyncio
FINGERPRINT = hashlib.sha256(b"123").hexdigest()


def order(**changes):
    values = {
        "request_id": "ticket-1",
        "symbol": "BTCUSDT",
        "side": "BUY",
        "origin": "board",
        "time_in_force": "GTC",
        "price": Decimal("100"),
        "quantity": Decimal("1"),
        "rationale": "written rationale",
        "line_ref": None,
        "line_price": None,
        "details": {},
    }
    return OrderClaim(**(values | changes))


class FakeJournal:
    def __init__(self):
        self.rows = []
        self.kill_flag = False
        self.global_killed = False
        self.global_checks = 0
        self.global_lock_held = False
        self.global_reason = None
        self.global_fence_is_blocked = False
        self.global_prepares = 0
        self.global_fences = 0
        self.on_claim = lambda: None
        self.on_dispatch = lambda: None
        self.lease_alive = True
        self.reads = 0

    def append(self, key, kind, **fields):
        self.rows.append(
            {
                "id": len(self.rows) + 1,
                "event_key": key,
                "kind": kind,
                "recorded_at": datetime.now(UTC),
                "details": {},
                **fields,
            }
        )

    async def events(self):
        self.reads += 1
        return list(self.rows)

    async def killed(self):
        return self.kill_flag

    async def wire_permitted(self, *, buy):
        if not self.lease_alive:
            raise RuntimeError("journal_lease_lost")
        return not self.kill_flag and not (buy and self.global_killed)

    async def prepare_global_entry(self):
        assert not self.global_lock_held
        self.global_prepares += 1
        return self.global_reason

    @asynccontextmanager
    async def entry_fence(self, *, buy):
        if buy:
            self.global_checks += 1
            self.global_fences += 1
            self.global_lock_held = True
        try:
            if buy and (self.global_killed or self.global_fence_is_blocked):
                raise FenceRefused("global_safety_changed")
            if self.kill_flag:
                raise FenceRefused("pilot_killed")
            yield
        finally:
            self.global_lock_held = False

    async def claim_order(self, claim):
        self.append(
            claim.key,
            "claim",
            request_id=claim.request_id,
            symbol=claim.symbol,
            side=claim.side,
            origin=claim.origin,
            time_in_force=claim.time_in_force,
            limit_price=claim.price,
            quantity=claim.quantity,
            rationale=claim.rationale,
            line_ref=claim.line_ref,
            line_price=claim.line_price,
            details=dict(claim.details),
            recorded_at=datetime.now(UTC),
        )
        self.on_claim()
        return True

    async def claim_cancel(self, request_id, *, order_key, symbol, order_id):
        self.append(
            claim_key(request_id, cancel=True),
            "cancel_claim",
            request_id=request_id,
            symbol=symbol,
            details={"order_key": order_key, "order_id": order_id},
        )
        return True

    async def dispatch(self, key, *, cancel=False, details=None):
        dispatch_kind = "cancel_dispatch" if cancel else "dispatch"
        outcome_kind = "cancel_outcome" if cancel else "outcome"
        if any(
            r["event_key"] == key and r["kind"] in {dispatch_kind, outcome_kind}
            for r in self.rows
        ):
            return False
        self.append(key, dispatch_kind, details=details or {})
        self.on_dispatch()
        return True

    async def not_sent(self, key, *, reason, cancel=False):
        dispatch_kind = "cancel_dispatch" if cancel else "dispatch"
        outcome_kind = "cancel_outcome" if cancel else "outcome"
        if any(
            r["event_key"] == key and r["kind"] in {dispatch_kind, outcome_kind}
            for r in self.rows
        ):
            return False
        self.append(key, outcome_kind, details={"status": "not_sent", "reason": reason})
        return True

    async def outcome(self, key, details, *, cancel=False):
        dispatch_kind = "cancel_dispatch" if cancel else "dispatch"
        outcome_kind = "cancel_outcome" if cancel else "outcome"
        if not any(
            r["event_key"] == key and r["kind"] == dispatch_kind for r in self.rows
        ):
            return False
        if any(r["event_key"] == key and r["kind"] == outcome_kind for r in self.rows):
            return False
        self.append(key, outcome_kind, details=dict(details))
        return True

    async def record_evidence(self, key, symbol, observation, fills):
        for fill in fills:
            self.append(
                key, "fill", symbol=symbol, trade_id=fill["trade_id"], details=fill
            )
        self.append(key, "observation", symbol=symbol, details=dict(observation))

    def own_buy(self):
        key = claim_key("prior-buy")
        at = datetime.now(UTC) - timedelta(seconds=5)
        self.append(
            key,
            "claim",
            request_id="prior-buy",
            symbol="BTCUSDT",
            side="BUY",
            origin="board",
            time_in_force="GTC",
            limit_price=Decimal("100"),
            quantity=Decimal("1"),
            rationale="prior buy rationale",
            line_ref=None,
            line_price=None,
            recorded_at=at,
        )
        self.append(key, "dispatch")
        self.append(
            key,
            "fill",
            symbol="BTCUSDT",
            trade_id="3",
            details={
                "trade_id": "3",
                "order_id": 1,
                "side": "BUY",
                "quantity": "1",
                "price": "100",
                "quote_quantity": "100",
                "commission": "0",
                "commission_asset": "BTC",
                "time_ms": int(at.timestamp() * 1000),
            },
        )
        self.append(
            key,
            "observation",
            symbol="BTCUSDT",
            details={
                "order_id": 1,
                "order_time_ms": int(at.timestamp() * 1000),
                "status": "FILLED",
                "executed_quantity": "1",
                "quote_quantity": "100",
            },
        )


class FakeExchange:
    def __init__(self, journal):
        self.journal = journal
        self.requests = []
        self.post_bodies = []
        self.free = "3"
        self.quote_free = "1000"
        self.bid = "100"
        self.ask = "100"
        self.fail_post = False
        self.post_error = None
        self.ack_valid = True
        self.cancelled = False
        self.cancel_client_id = None
        self.order_time_ms = 0
        self.filled = False
        self.fail_get = False
        self.order_get_queries = []

    def __call__(self, request):
        path = request.url.path
        self.requests.append((request.method, path))
        if path.endswith("apiRestrictions"):
            return httpx.Response(
                200,
                json={
                    "enableWithdrawals": False,
                    "enableMargin": False,
                    "enablePortfolioMarginTrading": False,
                    "enableInternalTransfer": False,
                    "enableFutures": True,
                    "permitsUniversalTransfer": True,
                    "enableSpotAndMarginTrading": True,
                },
            )
        if path == "/api/v3/account":
            return httpx.Response(
                200,
                json={
                    "uid": 123,
                    "accountType": "SPOT",
                    "canTrade": True,
                    "balances": [
                        {"asset": "BTC", "free": self.free},
                        {"asset": "USDT", "free": self.quote_free},
                    ],
                },
            )
        if path == "/api/v3/exchangeInfo":
            return httpx.Response(
                200,
                json={
                    "symbols": [
                        {
                            "symbol": "BTCUSDT",
                            "quoteAsset": "USDT",
                            "status": "TRADING",
                            "isSpotTradingAllowed": True,
                            "orderTypes": ["LIMIT"],
                            "filters": [
                                {
                                    "filterType": "PRICE_FILTER",
                                    "minPrice": "0.1",
                                    "maxPrice": "1000000",
                                    "tickSize": "0.1",
                                },
                                {
                                    "filterType": "LOT_SIZE",
                                    "minQty": "0.1",
                                    "maxQty": "100",
                                    "stepSize": "0.1",
                                },
                                {"filterType": "MIN_NOTIONAL", "minNotional": "1"},
                            ],
                        }
                    ]
                },
            )
        if path == "/api/v3/ticker/bookTicker":
            assert not self.journal.global_lock_held
            return httpx.Response(
                200,
                json={
                    "symbol": "BTCUSDT",
                    "bidPrice": self.bid,
                    "askPrice": self.ask,
                    "bidQty": "1",
                    "askQty": "1",
                },
            )
        if path == "/api/v3/myTrades":
            rows = []
            if self.filled:
                rows = [
                    {
                        "id": 17,
                        "orderId": 2,
                        "symbol": "BTCUSDT",
                        "price": "100",
                        "qty": "1",
                        "quoteQty": "100",
                        "commission": "0",
                        "commissionAsset": "BTC",
                        "time": self.order_time_ms,
                        "isBuyer": True,
                    }
                ]
            return httpx.Response(200, json=rows)
        if path == "/api/v3/order" and request.method == "POST":
            body = {
                key: values[0]
                for key, values in parse_qs(request.content.decode()).items()
            }
            self.post_bodies.append(body)
            self.cancelled = False
            self.filled = False
            self.order_time_ms = int(time.time() * 1000) - 1
            key = body["newClientOrderId"]
            assert any(
                r["event_key"] == key and r["kind"] == "claim"
                for r in self.journal.rows
            )
            assert any(
                r["event_key"] == key and r["kind"] == "dispatch"
                for r in self.journal.rows
            )
            assert not self.journal.global_lock_held
            if self.fail_post:
                raise httpx.ReadTimeout("synthetic", request=request)
            if self.post_error is not None:
                return httpx.Response(400, json=self.post_error)
            response = {
                "symbol": body["symbol"],
                "clientOrderId": key,
                "orderId": 2,
                "side": body["side"],
                "type": "LIMIT",
                "timeInForce": body["timeInForce"],
                "price": body["price"],
                "origQty": body["quantity"],
                "status": "NEW",
            }
            if not self.ack_valid:
                response["clientOrderId"] = "foreign"
            return httpx.Response(200, json=response)
        if path == "/api/v3/order" and request.method == "DELETE":
            body = {
                key: values[0]
                for key, values in parse_qs(request.content.decode()).items()
            }
            self.cancelled = True
            self.cancel_client_id = body["newClientOrderId"]
            return httpx.Response(
                200,
                json={
                    "symbol": body["symbol"],
                    "orderId": 2,
                    "origClientOrderId": self.post_bodies[-1]["newClientOrderId"],
                    "clientOrderId": self.cancel_client_id,
                    "status": "CANCELED",
                },
            )
        if path == "/api/v3/order" and request.method == "GET":
            self.order_get_queries.append(dict(request.url.params))
            if self.fail_get:
                raise httpx.ReadTimeout("synthetic", request=request)
            body = self.post_bodies[-1]
            now_ms = int(time.time() * 1000)
            return httpx.Response(
                200,
                json={
                    "symbol": body["symbol"],
                    "clientOrderId": self.cancel_client_id
                    if self.cancelled
                    else body["newClientOrderId"],
                    "orderId": 2,
                    "side": body["side"],
                    "type": "LIMIT",
                    "timeInForce": body["timeInForce"],
                    "price": body["price"],
                    "origQty": body["quantity"],
                    "status": "CANCELED"
                    if self.cancelled
                    else "FILLED"
                    if self.filled
                    else "NEW",
                    "executedQty": "1" if self.filled else "0",
                    "cummulativeQuoteQty": "100" if self.filled else "0",
                    "time": self.order_time_ms,
                    "updateTime": now_ms,
                },
            )
        raise AssertionError((request.method, path))


async def test_ack_identity_survives_immediate_get_failure_and_external_cancel(pilot):
    journal, exchange, client = pilot
    exchange.fail_get = True
    claim = order()
    result = await Admission(journal, client).place(
        claim, Confirmation(claim.request_id, claim.request_id)
    )
    assert result["status"] == "accepted"
    outcome = next(row for row in journal.rows if row["kind"] == "outcome")
    assert outcome["details"] == {"status": "accepted", "order_id": 2}
    assert not any(row["kind"] in {"observation", "fill"} for row in journal.rows)

    exchange.fail_get = False
    exchange.cancelled = True
    exchange.cancel_client_id = "external-cancel"
    result = await PilotOperations(journal, client).reconcile(
        claim.key, Confirmation(claim.request_id, claim.request_id)
    )
    assert result["status"] == "CANCELED"
    assert exchange.order_get_queries[-1]["orderId"] == "2"
    assert "origClientOrderId" not in exchange.order_get_queries[-1]


@pytest.fixture
def pilot(monkeypatch):
    monkeypatch.setenv("BINANCE_SPOT_LIVE_PILOT_ENABLED", "true")
    journal = FakeJournal()
    exchange = FakeExchange(journal)
    client = SpotClient(
        "FakeKey", "FakeSecret", FINGERPRINT, transport=httpx.MockTransport(exchange)
    )
    return journal, exchange, client


async def test_committed_claim_and_dispatch_precede_one_post_and_replay(pilot):
    journal, exchange, client = pilot
    try:
        service = Admission(journal, client)
        first = await service.place(order(), Confirmation("ticket-1", "ticket-1"))
        second = await service.place(order(), Confirmation("ticket-1", "ticket-1"))
        assert first == second == {"client_order_id": order().key, "status": "accepted"}
        assert len(exchange.post_bodies) == 1
        assert exchange.post_bodies[0]["timeInForce"] == "GTC"
        assert journal.global_checks == 2
        assert journal.global_prepares == journal.global_fences == 2
        assert any(row["kind"] == "observation" for row in journal.rows)
        with pytest.raises(OperationRefused, match="request_id_conflict"):
            await service.place(
                order(quantity=Decimal("0.9")), Confirmation("ticket-1", "ticket-1")
            )
        assert len(exchange.post_bodies) == 1
    finally:
        await client.aclose()


async def test_successful_cancel_settles_before_next_order_on_symbol(pilot):
    journal, exchange, client = pilot
    try:
        service = Admission(journal, client)
        assert (await service.place(order(), Confirmation("ticket-1", "ticket-1")))[
            "status"
        ] == "accepted"
        cancel = await PilotOperations(journal, client).cancel(
            order().key, Confirmation("cancel-1", "cancel-1")
        )
        assert cancel["status"] == "accepted"
        observations = [
            row
            for row in journal.rows
            if row["event_key"] == order().key and row["kind"] == "observation"
        ]
        assert observations[-1]["details"]["status"] == "CANCELED"
        next_order = order(request_id="ticket-2")
        assert (await service.place(next_order, Confirmation("ticket-2", "ticket-2")))[
            "status"
        ] == "accepted"
        assert len(exchange.post_bodies) == 2
    finally:
        await client.aclose()


@pytest.mark.parametrize("failure", ["timeout", "invalid_ack"])
async def test_ambiguous_post_is_never_resent(pilot, failure):
    journal, exchange, client = pilot
    exchange.fail_post = failure == "timeout"
    exchange.ack_valid = failure != "invalid_ack"
    try:
        service = Admission(journal, client)
        first = await service.place(order(), Confirmation("ticket-1", "ticket-1"))
        second = await service.place(order(), Confirmation("ticket-1", "ticket-1"))
        assert (
            first == second == {"client_order_id": order().key, "status": "uncertain"}
        )
        assert len(exchange.post_bodies) == 1
        # A matching GET resolves identity; the still-open buy keeps risk unknown.
        with pytest.raises(Refused, match="buy_risk_unknown"):
            await service.place(
                order(request_id="ticket-2"), Confirmation("ticket-2", "ticket-2")
            )
        assert len(exchange.post_bodies) == 1
    finally:
        await client.aclose()


@pytest.mark.parametrize(
    "error",
    [
        {"code": -1013, "msg": "Filter failure: PERCENT_PRICE"},
        {
            "code": -2010,
            "msg": "Account has insufficient balance for requested action.",
        },
    ],
)
async def test_proven_post_rejection_releases_only_that_claim_and_never_replays(
    pilot, error
):
    journal, exchange, client = pilot
    journal.own_buy()
    exchange.post_error = error
    try:
        service = Admission(journal, client)
        confirmation = Confirmation("ticket-1", "ticket-1")
        result = await service.place(order(), confirmation)
        assert result["status"] == "rejected" and result == await service.place(
            order(), confirmation
        )
        assert len(exchange.post_bodies) == 1
        exchange.post_error = None
        sell = order(
            request_id="sell-after-rejection",
            side="SELL",
            price=Decimal("100"),
            quantity=Decimal("0.5"),
        )
        assert (
            await service.place(sell, Confirmation(sell.request_id, sell.request_id))
        )["status"] == "accepted"
        assert (
            len(exchange.post_bodies) == 2
            and exchange.post_bodies[-1]["side"] == "SELL"
        )
    finally:
        await client.aclose()


@pytest.mark.parametrize("stage", ["before_claim", "after_claim"])
async def test_buy_free_usdt_is_checked_before_claim_and_send(pilot, stage):
    journal, exchange, client = pilot
    if stage == "before_claim":
        exchange.quote_free = "99"
    else:
        journal.on_claim = lambda: setattr(exchange, "quote_free", "99")
    try:
        if stage == "before_claim":
            with pytest.raises(Refused, match="account_free_quote_exceeded"):
                await Admission(journal, client).place(
                    order(), Confirmation("ticket-1", "ticket-1")
                )
            assert not journal.rows
        else:
            result = await Admission(journal, client).place(
                order(), Confirmation("ticket-1", "ticket-1")
            )
            assert (
                result["status"] == "not_sent"
                and result["reason"] == "account_free_quote_exceeded"
            )
        assert not exchange.post_bodies
    finally:
        await client.aclose()


@pytest.mark.parametrize(
    "change,reason",
    [
        ("pilot_kill", "pilot_killed"),
        ("global_kill", "global_safety_changed"),
        ("stale_book", "book_stale"),
        ("price", "buy_price_above_guard"),
    ],
)
async def test_post_claim_recheck_refuses_without_post(pilot, change, reason):
    journal, exchange, client = pilot
    original_book = client.book

    async def book(symbol):
        result = await original_book(symbol)
        if change == "stale_book" and any(
            row["kind"] == "claim" for row in journal.rows
        ):
            return Book(result.bid, result.ask, time.monotonic() - 6)
        return result

    client.book = book

    def after_claim():
        if change == "pilot_kill":
            journal.kill_flag = True
        elif change == "global_kill":
            journal.global_killed = True
        elif change == "price":
            exchange.ask = "99"
            exchange.bid = "99"

    journal.on_claim = after_claim
    try:
        result = await Admission(journal, client).place(
            order(), Confirmation("ticket-1", "ticket-1")
        )
        assert result == {
            "client_order_id": order().key,
            "status": "not_sent",
            "reason": reason,
        }
        assert not exchange.post_bodies
        assert not any(row["kind"] == "dispatch" for row in journal.rows)
    finally:
        await client.aclose()


async def test_fillwire_sells_owned_quantity_with_stored_line_and_ioc(pilot):
    journal, exchange, client = pilot
    journal.own_buy()
    claim = order(
        request_id="exit-1",
        side="SELL",
        origin="fillwire",
        time_in_force="IOC",
        price=Decimal("99.8"),
        quantity=Decimal("0.5"),
        rationale="line crossed",
        line_ref="line-1",
        line_price=Decimal("100"),
    )
    try:
        result = await Admission(journal, client).place(
            claim, Confirmation("exit-1", "exit-1")
        )
        assert result["status"] == "accepted"
        saved = next(
            row
            for row in journal.rows
            if row["event_key"] == claim.key and row["kind"] == "claim"
        )
        assert (saved["line_ref"], saved["line_price"], saved["rationale"]) == (
            "line-1",
            Decimal("100"),
            "line crossed",
        )
        assert (
            exchange.post_bodies[0]["side"] == "SELL"
            and exchange.post_bodies[0]["timeInForce"] == "IOC"
        )
    finally:
        await client.aclose()


async def test_sell_account_free_is_rechecked_after_claim(pilot):
    journal, exchange, client = pilot
    journal.own_buy()
    journal.on_claim = lambda: setattr(exchange, "free", "0.1")
    claim = order(
        request_id="exit-1", side="SELL", price=Decimal("100"), quantity=Decimal("0.5")
    )
    try:
        result = await Admission(journal, client).place(
            claim, Confirmation("exit-1", "exit-1")
        )
        assert (
            result["status"] == "not_sent"
            and result["reason"] == "account_free_exceeded"
        )
        assert not exchange.post_bodies
    finally:
        await client.aclose()


async def test_shared_global_kill_never_blocks_a_proven_exit(pilot):
    journal, exchange, client = pilot
    journal.own_buy()
    journal.global_killed = True
    journal.global_reason = "global_loss_kill"
    claim = order(
        request_id="exit-1", side="SELL", price=Decimal("100"), quantity=Decimal("0.5")
    )
    try:
        result = await Admission(journal, client).place(
            claim, Confirmation("exit-1", "exit-1")
        )
        assert result["status"] == "accepted" and len(exchange.post_bodies) == 1
        assert (
            journal.global_checks
            == journal.global_prepares
            == journal.global_fences
            == 0
        )
    finally:
        await client.aclose()


@pytest.mark.parametrize("stage", ["before_claim", "after_claim", "changed_watermark"])
async def test_shared_global_loss_or_changed_watermark_refuses_without_post(
    pilot, stage
):
    journal, exchange, client = pilot
    if stage == "before_claim":
        journal.global_reason = "global_loss_kill"
    elif stage == "after_claim":
        journal.on_claim = lambda: setattr(journal, "global_reason", "global_loss_kill")
    else:
        journal.on_claim = lambda: setattr(journal, "global_fence_is_blocked", True)
    try:
        if stage == "before_claim":
            with pytest.raises(OperationRefused, match="global_loss_kill"):
                await Admission(journal, client).place(
                    order(), Confirmation("ticket-1", "ticket-1")
                )
            assert not journal.rows
        else:
            result = await Admission(journal, client).place(
                order(), Confirmation("ticket-1", "ticket-1")
            )
            expected = (
                "global_loss_kill"
                if stage == "after_claim"
                else "global_safety_changed"
            )
            assert result["status"] == "not_sent" and result["reason"] == expected
        assert not exchange.post_bodies
    finally:
        await client.aclose()


@pytest.mark.parametrize(
    ("fresh_bid", "expected"), [("100.4", "100.2"), ("100.0", "99.9")]
)
async def test_fillwire_rounds_up_and_reprices_once_on_fresh_book(
    pilot, fresh_bid, expected
):
    journal, exchange, client = pilot
    journal.own_buy()
    exchange.bid = exchange.ask = "100.1"

    def new_book():
        exchange.bid = exchange.ask = fresh_bid

    journal.on_claim = new_book
    claim = order(
        request_id="exit-1",
        side="SELL",
        origin="fillwire",
        time_in_force="IOC",
        price=Decimal("99.8998"),
        quantity=Decimal("0.5"),
        rationale="line crossed",
        line_ref="line-1",
        line_price=Decimal("100"),
    )
    try:
        service = Admission(journal, client)
        result = await service.place(claim, Confirmation("exit-1", "exit-1"))
        assert result["status"] == "accepted"
        assert result == await service.place(claim, Confirmation("exit-1", "exit-1"))
        assert len(exchange.post_bodies) == 1
        assert exchange.post_bodies[0]["price"] == expected
        stored = next(
            row
            for row in journal.rows
            if row["event_key"] == claim.key and row["kind"] == "claim"
        )
        dispatch = next(
            row
            for row in journal.rows
            if row["event_key"] == claim.key and row["kind"] == "dispatch"
        )
        assert stored["limit_price"] == Decimal("99.9")
        assert dispatch["details"]["effective_limit_price"] == expected
        assert any(
            row["event_key"] == claim.key and row["kind"] == "observation"
            for row in journal.rows
        )
    finally:
        await client.aclose()


async def test_unowned_sell_and_disabled_bnb_refuse_before_claim(pilot):
    journal, exchange, client = pilot
    try:
        with pytest.raises(Refused, match="pilot_quantity_exceeded"):
            await Admission(journal, client).place(
                order(side="SELL"), Confirmation("ticket-1", "ticket-1")
            )
        for side in ("BUY", "SELL"):
            with pytest.raises(OperationRefused, match="bnb_fee_bound_unproven"):
                await Admission(journal, client).place(
                    order(symbol="BNBUSDT", side=side),
                    Confirmation("ticket-1", "ticket-1"),
                )
        assert not journal.rows and not exchange.post_bodies
    finally:
        await client.aclose()


async def test_gate_is_checked_before_journal_access(pilot, monkeypatch):
    journal, exchange, client = pilot
    monkeypatch.setenv("BINANCE_SPOT_LIVE_PILOT_ENABLED", "false")
    try:
        with pytest.raises(OperationRefused, match="order_gate_closed"):
            await Admission(journal, client).place(
                order(), Confirmation("ticket-1", "ticket-1")
            )
        assert journal.reads == 0 and not exchange.requests
    finally:
        await client.aclose()


async def test_day_change_after_dispatch_is_proven_not_sent_and_replayed(
    pilot, monkeypatch
):
    journal, exchange, client = pilot
    next_day = client_module._kst_today() + timedelta(days=1)
    monkeypatch.setattr(client_module, "_kst_today", lambda: next_day)
    try:
        service = Admission(journal, client)
        first = await service.place(order(), Confirmation("ticket-1", "ticket-1"))
        second = await service.place(order(), Confirmation("ticket-1", "ticket-1"))
        assert (
            first
            == second
            == {
                "client_order_id": order().key,
                "status": "not_sent",
                "reason": "pre_wire_refused",
            }
        )
        assert not exchange.post_bodies
        assert any(row["kind"] == "dispatch" for row in journal.rows)
        assert any(
            row["kind"] == "outcome"
            and row["details"].get("proof") == "client_pre_wire"
            for row in journal.rows
        )
        from app.services.brokers.binance.spot_live_pilot.projection import project

        snapshot = project(journal.rows, now=datetime.now(UTC))
        assert not snapshot.uncertain_symbols and snapshot.open_buy_cost_usdt == 0
    finally:
        await client.aclose()


async def test_kill_can_latch_during_slow_pre_send_book(pilot):
    journal, exchange, client = pilot
    started, resume = asyncio.Event(), asyncio.Event()
    original_book = client.book
    count = 0

    async def slow_book(symbol):
        nonlocal count
        count += 1
        if count == 2:
            started.set()
            await resume.wait()
        return await original_book(symbol)

    client.book = slow_book
    try:
        task = asyncio.create_task(
            Admission(journal, client).place(
                order(), Confirmation("ticket-1", "ticket-1")
            )
        )
        await asyncio.wait_for(started.wait(), timeout=1)
        assert not journal.global_lock_held
        journal.kill_flag = True
        resume.set()
        result = await asyncio.wait_for(task, timeout=1)
        assert result["status"] == "not_sent" and result["reason"] == "pilot_killed"
        assert not exchange.post_bodies
    finally:
        await client.aclose()


async def test_watermark_change_before_claim_refuses_without_post(pilot):
    journal, exchange, client = pilot
    original_book = client.book

    async def changed_book(symbol):
        book = await original_book(symbol)
        journal.global_fence_is_blocked = True
        return book

    client.book = changed_book
    try:
        with pytest.raises(OperationRefused, match="global_safety_changed"):
            await Admission(journal, client).place(
                order(), Confirmation("ticket-1", "ticket-1")
            )
        assert not journal.rows and not exchange.post_bodies
    finally:
        await client.aclose()


async def test_lost_journal_lease_and_kill_after_dispatch_prevent_wire(pilot):
    journal, exchange, client = pilot

    def lose_lease_and_kill():
        journal.lease_alive = False
        journal.kill_flag = True

    journal.on_dispatch = lose_lease_and_kill
    try:
        result = await Admission(journal, client).place(
            order(), Confirmation("ticket-1", "ticket-1")
        )
        assert result["status"] == "not_sent"
        assert any(row["kind"] == "dispatch" for row in journal.rows)
        assert not exchange.post_bodies
    finally:
        await client.aclose()


async def test_fillwire_line_floor_is_rounded_up_and_cannot_exceed_notional_cap(pilot):
    journal, exchange, client = pilot
    journal.own_buy()
    claim = order(
        request_id="line-floor",
        side="SELL",
        origin="fillwire",
        time_in_force="IOC",
        price=Decimal("1"),
        quantity=Decimal("0.5"),
        rationale="line crossed",
        line_ref="line-2",
        line_price=Decimal("101.03"),
    )
    try:
        result = await Admission(journal, client).place(
            claim, Confirmation("line-floor", "line-floor")
        )
        assert (
            result["status"] == "accepted"
            and exchange.post_bodies[0]["price"] == "100.1"
        )
        too_large = order(
            request_id="line-too-large",
            side="SELL",
            origin="fillwire",
            time_in_force="IOC",
            price=Decimal("1"),
            quantity=Decimal("2"),
            rationale="line crossed",
            line_ref="line-2",
            line_price=Decimal("101.03"),
        )
        with pytest.raises(FilterError, match="order_notional_limit"):
            await Admission(journal, client).place(
                too_large, Confirmation("line-too-large", "line-too-large")
            )
        assert len(exchange.post_bodies) == 1
    finally:
        await client.aclose()


async def test_new_sell_refreshes_later_filled_owned_gtc_order(pilot):
    journal, exchange, client = pilot
    try:
        service = Admission(journal, client)
        assert (await service.place(order(), Confirmation("ticket-1", "ticket-1")))[
            "status"
        ] == "accepted"
        exchange.filled = True
        sell = order(
            request_id="protective-exit",
            side="SELL",
            price=Decimal("100"),
            quantity=Decimal("0.5"),
        )
        result = await service.place(
            sell, Confirmation(sell.request_id, sell.request_id)
        )
        assert (
            result["status"] == "accepted"
            and exchange.post_bodies[-1]["side"] == "SELL"
        )
        assert any(
            row["kind"] == "fill" and row["event_key"] == order().key
            for row in journal.rows
        )
    finally:
        await client.aclose()


async def test_buy_refreshes_old_terminal_order_before_shared_unknown_check(pilot):
    journal, exchange, client = pilot
    try:
        service = Admission(journal, client)
        await service.place(order(), Confirmation("ticket-1", "ticket-1"))
        exchange.filled = True
        original_check = journal.prepare_global_entry

        async def check_observations():
            observations = [row for row in journal.rows if row["kind"] == "observation"]
            if observations and observations[-1]["details"]["status"] != "FILLED":
                journal.global_killed = True
                return "global_loss_kill"
            return await original_check()

        journal.prepare_global_entry = check_observations
        second = order(request_id="ticket-2")
        result = await service.place(second, Confirmation("ticket-2", "ticket-2"))
        assert result["status"] == "accepted" and not journal.global_killed
        assert len(exchange.post_bodies) == 2
    finally:
        await client.aclose()


async def test_failed_refresh_does_not_suppress_shared_unknown_check(pilot):
    journal, exchange, client = pilot
    try:
        service = Admission(journal, client)
        await service.place(order(), Confirmation("ticket-1", "ticket-1"))
        exchange.fail_get = True
        calls = 0

        async def unknown_check():
            nonlocal calls
            calls += 1
            journal.global_killed = True
            return "global_loss_kill"

        journal.prepare_global_entry = unknown_check
        with pytest.raises(OperationRefused, match="global_loss_kill"):
            await service.place(
                order(request_id="ticket-2"), Confirmation("ticket-2", "ticket-2")
            )
        assert calls == 1 and journal.global_killed and len(exchange.post_bodies) == 1
    finally:
        await client.aclose()
