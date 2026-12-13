"""GET-only recovery never resends or touches a foreign order."""

from decimal import Decimal

import pytest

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


@pytest.fixture
def enabled(monkeypatch):
    monkeypatch.setenv("BINANCE_SPOT_LIVE_PILOT_ENABLED", "true")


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


async def test_padded_zero_observation_then_terminal_reconciliation(enabled):
    journal, broker = FakeJournal(), FakeClient()
    broker.order.update(executedQty="0.00000000", cummulativeQuoteQty="0.00000000")
    service = PilotOperations(journal, broker)
    await service.reconcile(ORDER_KEY, Confirmation("order-1", "order-1"))
    observation = journal.rows[-1]["details"]
    assert observation["executed_quantity"] == "0.00000000"
    # Legacy journal rows used str(Decimal), which produced exponent notation.
    observation["executed_quantity"] = "0E-8"
    observation["quote_quantity"] = "0E-8"
    broker.order["status"] = "CANCELED"
    result = await service.reconcile(ORDER_KEY, Confirmation("order-1", "order-1"))
    assert result["status"] == "CANCELED"


@pytest.mark.parametrize("replacement", ["new_id", "changed_commission"])
async def test_reconcile_rejects_replacement_or_changed_prior_fill(
    enabled, replacement
):
    journal, broker = FakeJournal(), FakeClient()
    broker.order.update(
        status="PARTIALLY_FILLED", executedQty="0.5", cummulativeQuoteQty="50"
    )
    trade = {
        "id": 17,
        "orderId": 101,
        "symbol": "BTCUSDT",
        "price": "100",
        "qty": "0.5",
        "quoteQty": "50",
        "commission": "0.00000010",
        "commissionAsset": "BTC",
        "time": 1798761600000,
        "isBuyer": True,
    }
    broker.trade_rows = [trade]
    service = PilotOperations(journal, broker)
    await service.reconcile(ORDER_KEY, Confirmation("order-1", "order-1"))
    before = list(journal.rows)
    broker.order["status"] = "CANCELED"
    broker.trade_rows = [
        {**trade, "id": 18}
        if replacement == "new_id"
        else {**trade, "commission": "0.00000011"}
    ]
    with pytest.raises(OperationRefused, match="trade_history_conflict"):
        await service.reconcile(ORDER_KEY, Confirmation("order-1", "order-1"))
    assert journal.rows == before


async def test_reconcile_accepts_existing_fill_with_equivalent_decimal_and_new_fill(
    enabled,
):
    journal, broker = FakeJournal(), FakeClient()
    broker.order.update(
        status="PARTIALLY_FILLED", executedQty="0.5", cummulativeQuoteQty="50"
    )
    trade = {
        "id": 17,
        "orderId": 101,
        "symbol": "BTCUSDT",
        "price": "100",
        "qty": "0.5",
        "quoteQty": "50",
        "commission": "0.00000010",
        "commissionAsset": "BTC",
        "time": 1798761600000,
        "isBuyer": True,
    }
    broker.trade_rows = [trade]
    service = PilotOperations(journal, broker)
    await service.reconcile(ORDER_KEY, Confirmation("order-1", "order-1"))
    stored = next(row for row in journal.rows if row["kind"] == "fill")
    assert stored["details"]["commission"] == "0.00000010"
    stored["details"]["commission"] = "1E-7"  # legacy equivalent spelling
    broker.order.update(status="FILLED", executedQty="1", cummulativeQuoteQty="100")
    broker.trade_rows = [trade, {**trade, "id": 18}]
    result = await service.reconcile(ORDER_KEY, Confirmation("order-1", "order-1"))
    assert result["status"] == "FILLED"
    assert {row["trade_id"] for row in journal.rows if row["kind"] == "fill"} == {
        "17",
        "18",
    }
