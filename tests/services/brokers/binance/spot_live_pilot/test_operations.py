"""Recovery and cancellation never resend or touch a foreign order."""

from decimal import Decimal

import pytest

from app.services.brokers.binance.spot_live_pilot.client import (
    ClientError,
    ExchangeRejected,
    PreWireRefused,
)
from app.services.brokers.binance.spot_live_pilot.journal import claim_key
from app.services.brokers.binance.spot_live_pilot.operations import (
    Confirmation,
    OperationRefused,
    PilotOperations,
)

pytestmark = pytest.mark.asyncio
ORDER_KEY = claim_key("order-1")
ORDER = {
    "symbol": "BTCUSDT",
    "orderId": 101,
    "clientOrderId": ORDER_KEY,
    "price": "100",
    "origQty": "1",
    "executedQty": "0",
    "cummulativeQuoteQty": "0",
    "status": "NEW",
    "timeInForce": "GTC",
    "type": "LIMIT",
    "side": "BUY",
    "time": 1798761599000,
    "updateTime": 1798761600000,
}


class FakeJournal:
    def __init__(self):
        self.rows = [
            {
                "id": 1,
                "event_key": ORDER_KEY,
                "kind": "claim",
                "request_id": "order-1",
                "symbol": "BTCUSDT",
                "side": "BUY",
                "time_in_force": "GTC",
                "limit_price": Decimal("100"),
                "quantity": Decimal("1"),
                "details": {},
            },
            {"id": 2, "event_key": ORDER_KEY, "kind": "dispatch", "details": {}},
        ]
        self.reads = 0

    def append(self, **row):
        self.rows.append({"id": len(self.rows) + 1, **row})

    async def events(self):
        self.reads += 1
        return list(self.rows)

    async def record_evidence(self, key, symbol, observation, fills):
        for fill in fills:
            if not any(
                row.get("kind") == "fill" and row.get("trade_id") == fill["trade_id"]
                for row in self.rows
            ):
                self.append(
                    event_key=key,
                    kind="fill",
                    symbol=symbol,
                    trade_id=fill["trade_id"],
                    details=dict(fill),
                )
        self.append(
            event_key=key, kind="observation", symbol=symbol, details=dict(observation)
        )

    async def claim_cancel(self, request_id, *, order_key, symbol, order_id):
        self.append(
            event_key=claim_key(request_id, cancel=True),
            kind="cancel_claim",
            request_id=request_id,
            symbol=symbol,
            details={"order_key": order_key, "order_id": order_id},
        )
        return True

    async def dispatch(self, key, *, cancel=False):
        kind = "cancel_dispatch" if cancel else "dispatch"
        if any(
            row.get("kind") == kind and row.get("event_key") == key for row in self.rows
        ):
            return False
        self.append(event_key=key, kind=kind, details={})
        return True

    async def not_sent(self, key, *, reason, cancel=False):
        dispatch_kind = "cancel_dispatch" if cancel else "dispatch"
        if any(
            row.get("kind") == dispatch_kind and row.get("event_key") == key
            for row in self.rows
        ):
            return False
        self.append(
            event_key=key,
            kind="cancel_outcome" if cancel else "outcome",
            details={"status": "not_sent", "reason": reason},
        )
        return True

    async def outcome(self, key, details, *, cancel=False):
        self.append(
            event_key=key,
            kind="cancel_outcome" if cancel else "outcome",
            details=dict(details),
        )
        return True


class FakeClient:
    def __init__(self, *, timeout=False):
        self.calls = []
        self.timeout = timeout
        self.order = dict(ORDER)
        self.trade_rows = []

    async def readiness(self):
        self.calls.append("readiness")

    async def get_order(self, symbol, **kwargs):
        self.calls.append("GET /order")
        return dict(self.order)

    async def trades(self, symbol, order_id):
        self.calls.append("GET /myTrades")
        return list(self.trade_rows)

    async def cancel(self, *, request_id, confirm, symbol, order_id, before_send):
        if await before_send() is not True:
            raise ClientError("dispatch_fence_refused")
        self.calls.append("DELETE /order")
        if self.timeout:
            raise ClientError("send_uncertain")
        return {
            "symbol": symbol,
            "orderId": order_id,
            "origClientOrderId": ORDER_KEY,
            "clientOrderId": claim_key(request_id, cancel=True),
            "status": "CANCELED",
        }


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setenv("BINANCE_SPOT_LIVE_PILOT_ENABLED", "true")


async def test_gate_refuses_before_database_or_broker(monkeypatch):
    monkeypatch.setenv("BINANCE_SPOT_LIVE_PILOT_ENABLED", "false")
    journal, broker = FakeJournal(), FakeClient()
    with pytest.raises(OperationRefused, match="order_gate_closed"):
        await PilotOperations(journal, broker).cancel(
            ORDER_KEY, Confirmation("cancel-1", "cancel-1")
        )
    assert journal.reads == 0 and broker.calls == []


async def test_owned_cancel_is_allowed_when_killed_fenced_once_and_replayed(enabled):
    journal, broker = FakeJournal(), FakeClient()
    journal.append(event_key="kill", kind="kill", details={})
    service = PilotOperations(journal, broker)
    confirmation = Confirmation("cancel-1", "cancel-1")
    first = await service.cancel(ORDER_KEY, confirmation)
    second = await service.cancel(ORDER_KEY, confirmation)
    assert (
        first
        == second
        == {"cancel_id": claim_key("cancel-1", cancel=True), "status": "accepted"}
    )
    assert broker.calls.count("DELETE /order") == 1
    assert any(row["kind"] == "cancel_dispatch" for row in journal.rows)


async def test_foreign_order_is_never_cancelled(enabled):
    journal, broker = FakeJournal(), FakeClient()
    with pytest.raises(OperationRefused, match="pilot_order_not_found"):
        await PilotOperations(journal, broker).cancel(
            "foreign", Confirmation("cancel-1", "cancel-1")
        )
    assert "DELETE /order" not in broker.calls and "GET /order" not in broker.calls


async def test_mismatched_exchange_identity_is_not_cancelled(enabled):
    journal, broker = FakeJournal(), FakeClient()
    broker.order["clientOrderId"] = "foreign"
    with pytest.raises(OperationRefused, match="order_evidence_incomplete"):
        await PilotOperations(journal, broker).cancel(
            ORDER_KEY, Confirmation("cancel-1", "cancel-1")
        )
    assert "DELETE /order" not in broker.calls and len(journal.rows) == 2


async def test_terminal_order_cannot_be_reopened_by_a_stale_get(enabled):
    journal, broker = FakeJournal(), FakeClient()
    journal.append(
        event_key=ORDER_KEY,
        kind="observation",
        symbol="BTCUSDT",
        details={
            "status": "CANCELED",
            "order_id": 101,
            "executed_quantity": "0",
            "quote_quantity": "0",
        },
    )
    with pytest.raises(OperationRefused, match="order_observation_regressed"):
        await PilotOperations(journal, broker).cancel(
            ORDER_KEY, Confirmation("cancel-1", "cancel-1")
        )
    assert "DELETE /order" not in broker.calls


async def test_ambiguous_cancel_is_not_resent(enabled):
    journal, broker = FakeJournal(), FakeClient(timeout=True)
    service = PilotOperations(journal, broker)
    confirmation = Confirmation("cancel-1", "cancel-1")
    assert (await service.cancel(ORDER_KEY, confirmation))["status"] == "uncertain"
    assert (await service.cancel(ORDER_KEY, confirmation))["status"] == "uncertain"
    assert broker.calls.count("DELETE /order") == 1
    with pytest.raises(OperationRefused, match="cancel_unresolved"):
        await service.cancel(ORDER_KEY, Confirmation("cancel-2", "cancel-2"))


async def test_cancel_proven_pre_wire_refusal_replays_without_delete(enabled):
    class LocalRefusal(FakeClient):
        async def cancel(self, *, before_send, **kwargs):
            assert await before_send() is True
            raise PreWireRefused("order_gate_closed")

    journal, broker = FakeJournal(), LocalRefusal()
    service = PilotOperations(journal, broker)
    confirmation = Confirmation("cancel-1", "cancel-1")
    first = await service.cancel(ORDER_KEY, confirmation)
    assert first == await service.cancel(ORDER_KEY, confirmation)
    assert first["status"] == "not_sent" and "DELETE /order" not in broker.calls
    assert any(row["kind"] == "cancel_dispatch" for row in journal.rows)
    assert any(
        row["kind"] == "cancel_outcome"
        and row["details"].get("proof") == "client_pre_wire"
        for row in journal.rows
    )


async def test_proven_cancel_rejection_requires_fresh_get_before_new_cancel(enabled):
    class RejectOnce(FakeClient):
        async def cancel(self, *, before_send, **kwargs):
            assert await before_send() is True
            self.calls.append("DELETE /order")
            if self.calls.count("DELETE /order") == 1:
                raise ExchangeRejected(
                    {
                        "status": "rejected",
                        "proof": "binance_400",
                        "http_status": 400,
                        "binance_code": -1021,
                        "reason": "cancel_timestamp_rejected",
                    }
                )
            return {
                "symbol": kwargs["symbol"],
                "orderId": kwargs["order_id"],
                "origClientOrderId": ORDER_KEY,
                "clientOrderId": claim_key(kwargs["request_id"], cancel=True),
                "status": "CANCELED",
            }

    journal, broker = FakeJournal(), RejectOnce()
    service = PilotOperations(journal, broker)
    first = Confirmation("cancel-1", "cancel-1")
    assert (await service.cancel(ORDER_KEY, first))["status"] == "rejected"
    assert (await service.cancel(ORDER_KEY, first))["status"] == "rejected"
    assert broker.calls.count("DELETE /order") == 1
    prior_gets = broker.calls.count("GET /order")
    assert (await service.cancel(ORDER_KEY, Confirmation("cancel-2", "cancel-2")))[
        "status"
    ] == "accepted"
    assert (
        broker.calls.count("GET /order") > prior_gets
        and broker.calls.count("DELETE /order") == 2
    )


async def test_pre_send_cancel_orphan_is_closed_before_a_new_claim(enabled):
    journal, broker = FakeJournal(), FakeClient()
    old = claim_key("cancel-old", cancel=True)
    journal.append(
        event_key=old,
        kind="cancel_claim",
        request_id="cancel-old",
        symbol="BTCUSDT",
        details={"order_key": ORDER_KEY, "order_id": 101},
    )
    result = await PilotOperations(journal, broker).cancel(
        ORDER_KEY, Confirmation("cancel-new", "cancel-new")
    )
    assert result["status"] == "accepted"
    assert any(
        row["kind"] == "cancel_outcome"
        and row["event_key"] == old
        and row["details"]["status"] == "not_sent"
        for row in journal.rows
    )
    assert broker.calls.count("DELETE /order") == 1


async def test_pre_send_order_orphan_is_closed_without_a_get_or_post(enabled):
    journal, broker = FakeJournal(), FakeClient()
    journal.rows = journal.rows[:1]
    result = await PilotOperations(journal, broker).reconcile(
        ORDER_KEY, Confirmation("order-1", "order-1")
    )
    assert result["status"] == "not_sent"
    assert "GET /order" not in broker.calls and "DELETE /order" not in broker.calls


async def test_reconcile_skips_get_for_proven_pre_wire_refusal(enabled):
    journal, broker = FakeJournal(), FakeClient()
    journal.append(
        event_key=ORDER_KEY,
        kind="outcome",
        details={
            "status": "not_sent",
            "reason": "pre_wire_refused",
            "proof": "client_pre_wire",
        },
    )
    result = await PilotOperations(journal, broker).reconcile(
        ORDER_KEY, Confirmation("order-1", "order-1")
    )
    assert result == {"client_order_id": ORDER_KEY, "status": "not_sent", "fills": []}
    assert "GET /order" not in broker.calls


async def test_cancel_ack_without_terminal_status_stays_uncertain(enabled):
    class MissingStatus(FakeClient):
        async def cancel(self, **kwargs):
            result = await super().cancel(**kwargs)
            result.pop("status")
            return result

    journal, broker = FakeJournal(), MissingStatus()
    result = await PilotOperations(journal, broker).cancel(
        ORDER_KEY, Confirmation("cancel-1", "cancel-1")
    )
    assert result["status"] == "uncertain"
    assert broker.calls.count("DELETE /order") == 1


async def test_cancel_ack_is_not_reported_accepted_without_durable_outcome(enabled):
    journal, broker = FakeJournal(), FakeClient()

    async def fail_outcome(*_args, **_kwargs):
        return False

    journal.outcome = fail_outcome
    with pytest.raises(OperationRefused, match="cancel_outcome_conflict"):
        await PilotOperations(journal, broker).cancel(
            ORDER_KEY, Confirmation("cancel-1", "cancel-1")
        )
    assert broker.calls.count("DELETE /order") == 1
    assert not any(row["kind"] == "cancel_outcome" for row in journal.rows)


async def test_reconcile_records_only_matching_get_evidence(enabled):
    journal, broker = FakeJournal(), FakeClient()
    broker.order.update(status="FILLED", executedQty="1", cummulativeQuoteQty="100")
    broker.trade_rows = [
        {
            "id": 5,
            "orderId": 101,
            "symbol": "BTCUSDT",
            "price": "100",
            "qty": "1",
            "quoteQty": "100",
            "commission": "0.001",
            "commissionAsset": "BTC",
            "time": 1798761600000,
            "isBuyer": True,
        }
    ]
    result = await PilotOperations(journal, broker).reconcile(
        ORDER_KEY, Confirmation("order-1", "order-1")
    )
    assert result["status"] == "FILLED" and result["fills"][0]["commission"] == "0.001"
    assert not any(
        call.startswith("DELETE") or call.startswith("POST") for call in broker.calls
    )
    assert any(row["kind"] == "fill" for row in journal.rows)


async def test_reconcile_external_cancel_with_bound_order_id_and_complete_fills(
    enabled,
):
    journal, broker = FakeJournal(), FakeClient()
    journal.append(
        event_key=ORDER_KEY,
        kind="observation",
        symbol="BTCUSDT",
        details={
            "order_id": 101,
            "order_time_ms": ORDER["time"],
            "status": "NEW",
            "executed_quantity": "0",
            "quote_quantity": "0",
        },
    )
    broker.order.update(
        clientOrderId="external-cancel",
        status="CANCELED",
        executedQty="0.5",
        cummulativeQuoteQty="50",
    )
    broker.trade_rows = [
        {
            "id": 9,
            "orderId": 101,
            "symbol": "BTCUSDT",
            "price": "100",
            "qty": "0.5",
            "quoteQty": "50",
            "commission": "0",
            "commissionAsset": "BTC",
            "time": 1798761600000,
            "isBuyer": True,
        }
    ]
    result = await PilotOperations(journal, broker).reconcile(
        ORDER_KEY, Confirmation("order-1", "order-1")
    )
    assert result["status"] == "CANCELED" and result["fills"][0]["trade_id"] == "9"
    assert any(
        row["kind"] == "observation" and row["details"]["status"] == "CANCELED"
        for row in journal.rows
    )


async def test_reconcile_rejects_incomplete_trades_without_recording(enabled):
    journal, broker = FakeJournal(), FakeClient()
    broker.order.update(status="FILLED", executedQty="1", cummulativeQuoteQty="100")
    with pytest.raises(OperationRefused, match="order_evidence_incomplete"):
        await PilotOperations(journal, broker).reconcile(
            ORDER_KEY, Confirmation("order-1", "order-1")
        )
    assert len(journal.rows) == 2
