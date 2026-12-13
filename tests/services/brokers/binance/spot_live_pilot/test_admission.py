"""Placement uses the real client with a counted fake exchange and journal."""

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
from app.services.brokers.binance.spot_live_pilot.journal import OrderClaim, claim_key
from app.services.brokers.binance.spot_live_pilot.operations import (
    Confirmation,
    OperationRefused,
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

    async def prepare_global_entry(self):
        assert not self.global_lock_held
        self.global_prepares += 1
        return self.global_reason

    async def global_entry_blocked(self):
        assert self.global_lock_held
        self.global_fences += 1
        return self.global_fence_is_blocked

    @asynccontextmanager
    async def global_entry_lock(self):
        self.global_checks += 1
        self.global_lock_held = True
        try:
            yield self.global_killed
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
            recorded_at=datetime.now(UTC),
        )
        self.on_claim()
        return True

    async def dispatch(self, key):
        if any(
            r["event_key"] == key and r["kind"] in {"dispatch", "outcome"}
            for r in self.rows
        ):
            return False
        self.append(key, "dispatch")
        return True

    async def not_sent(self, key, *, reason):
        if any(
            r["event_key"] == key and r["kind"] in {"dispatch", "outcome"}
            for r in self.rows
        ):
            return False
        self.append(key, "outcome", details={"status": "not_sent", "reason": reason})
        return True

    async def outcome(self, key, details):
        if not any(
            r["event_key"] == key and r["kind"] == "dispatch" for r in self.rows
        ):
            return False
        if any(r["event_key"] == key and r["kind"] == "outcome" for r in self.rows):
            return False
        self.append(key, "outcome", details=dict(details))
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
        self.bid = "100"
        self.ask = "100"
        self.fail_post = False
        self.ack_valid = True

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
                        {"asset": "USDT", "free": "1000"},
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
            return httpx.Response(200, json=[])
        if path == "/api/v3/order" and request.method == "POST":
            body = {
                key: values[0]
                for key, values in parse_qs(request.content.decode()).items()
            }
            self.post_bodies.append(body)
            key = body["newClientOrderId"]
            assert any(
                r["event_key"] == key and r["kind"] == "claim"
                for r in self.journal.rows
            )
            assert any(
                r["event_key"] == key and r["kind"] == "dispatch"
                for r in self.journal.rows
            )
            if body["side"] == "BUY":
                assert self.journal.global_lock_held
            if self.fail_post:
                raise httpx.ReadTimeout("synthetic", request=request)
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
        if path == "/api/v3/order" and request.method == "GET":
            body = self.post_bodies[-1]
            now_ms = int(time.time() * 1000)
            return httpx.Response(
                200,
                json={
                    "symbol": body["symbol"],
                    "clientOrderId": body["newClientOrderId"],
                    "orderId": 2,
                    "side": body["side"],
                    "type": "LIMIT",
                    "timeInForce": body["timeInForce"],
                    "price": body["price"],
                    "origQty": body["quantity"],
                    "status": "NEW",
                    "executedQty": "0",
                    "cummulativeQuoteQty": "0",
                    "time": now_ms - 1,
                    "updateTime": now_ms,
                },
            )
        raise AssertionError((request.method, path))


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
        with pytest.raises(Refused, match="symbol_uncertain"):
            await service.place(
                order(request_id="ticket-2"), Confirmation("ticket-2", "ticket-2")
            )
        assert len(exchange.post_bodies) == 1
    finally:
        await client.aclose()


@pytest.mark.parametrize(
    "change,reason",
    [
        ("pilot_kill", "pilot_killed"),
        ("global_kill", "global_killed"),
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


async def test_fillwire_exact_formula_cannot_be_rounded_to_the_tick(pilot):
    journal, exchange, client = pilot
    journal.own_buy()
    exchange.bid = exchange.ask = "100.1"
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
        with pytest.raises(FilterError, match="price_off_exchange_grid"):
            await Admission(journal, client).place(
                claim, Confirmation("exit-1", "exit-1")
            )
        rounded = order(
            request_id="exit-2",
            side="SELL",
            origin="fillwire",
            time_in_force="IOC",
            price=Decimal("99.9"),
            quantity=Decimal("0.5"),
            rationale="line crossed",
            line_ref="line-1",
            line_price=Decimal("100"),
        )
        with pytest.raises(Refused, match="fillwire_price_mismatch"):
            await Admission(journal, client).place(
                rounded, Confirmation("exit-2", "exit-2")
            )
        assert not exchange.post_bodies
        assert all(
            row.get("request_id") == "prior-buy"
            for row in journal.rows
            if row["kind"] == "claim"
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
