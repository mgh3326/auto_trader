"""Live evidence is account-scoped and missing evidence never settles an order."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.execution_intent_gateway.decisions import ChildSnapshot, ChildState
from app.services.execution_intent_gateway.plan_binding import KisLiveLedgerSettlement
from app.services.execution_intent_gateway.query import SqlLedgerEvidenceReader
from tests.services.execution_intent_gateway.support import NOW, intent_snapshot


class Session:
    def __init__(self, rows):
        self.rows = rows
        self.statements = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        pass

    async def execute(self, statement):
        self.statements.append(str(statement))
        return self.rows

    async def scalars(self, statement):
        self.statements.append(str(statement))
        return self.rows

    async def rollback(self):
        pass


@pytest.mark.asyncio
async def test_live_settlement_requires_a_number_and_terminal_status():
    session = Session(
        [
            ("a", "filled", "123"),
            ("b", "cancelled", "456"),
            ("c", "pending", "789"),
            ("d", "filled", None),
        ]
    )
    result = await KisLiveLedgerSettlement().terminal(
        session, ["a", "b", "c", "d", "missing"]
    )
    assert result == {"a": True, "b": True, "c": False, "d": False}
    assert "account_mode" in session.statements[0]


@pytest.mark.asyncio
async def test_live_evidence_uses_the_live_ledger_and_live_fill_scope(monkeypatch):
    child = ChildSnapshot(
        child_id=1,
        idempotency_key="submit-key-1",
        request_digest="digest",
        action="submit",
        target_idempotency_key=None,
        quantity=2,
        limit_price_krw=70000,
        state=ChildState.ACCEPTED,
        refusal_reason=None,
        broker_order_id="123",
        result=None,
        created_at=NOW,
    )
    intent = intent_snapshot(account="kis_live", symbol="005930")
    row = SimpleNamespace(
        idempotency_key="submit-key-1", order_no="123", status="partial", filled_qty=1
    )
    session = Session([row])
    reader = SqlLedgerEvidenceReader(lambda: session)
    executions = AsyncMock(return_value=({}, {}))
    monkeypatch.setattr(reader, "_executions", executions)
    result = await reader.read(intent, [child])
    evidence = result.orders_by_root["submit-key-1"][0]
    assert evidence.lifecycle_state == "fill" and evidence.filled_qty == 1
    assert "kis_live_order_ledger" in session.statements[1]
    assert executions.await_args.kwargs["account_mode"] == "live"
    assert executions.await_args.kwargs["side"] == "buy"


@pytest.mark.asyncio
async def test_cancel_with_unknown_fill_does_not_invent_zero(monkeypatch):
    child = ChildSnapshot(
        child_id=1,
        idempotency_key="submit-key-1",
        request_digest="digest",
        action="submit",
        target_idempotency_key=None,
        quantity=2,
        limit_price_krw=70000,
        state=ChildState.ACCEPTED,
        refusal_reason=None,
        broker_order_id="123",
        result=None,
        created_at=NOW,
    )
    intent = intent_snapshot(account="kis_live", symbol="005930")
    row = SimpleNamespace(
        idempotency_key="submit-key-1",
        order_no="123",
        status="cancelled",
        filled_qty=None,
    )
    reader = SqlLedgerEvidenceReader(lambda: Session([row]))
    monkeypatch.setattr(reader, "_executions", AsyncMock(return_value=({}, {})))
    result = await reader.read(intent, [child])
    assert result.orders_by_root["submit-key-1"][0].filled_qty is None


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_writer", ["cancel_ack", "day_expiry"])
@pytest.mark.parametrize("has_fill", [False, True])
async def test_terminal_writer_null_fill_needs_empty_effective_execution_ledger(
    monkeypatch, terminal_writer, has_fill
):
    """Exercise both real terminal writers, then read their actual written values."""
    import datetime

    from app.core.timezone import KST
    from app.mcp_server.tooling import kis_live_ledger, orders_modify_cancel
    from app.services.execution_intent_gateway.query import build_reconciliation
    from tests.mcp_server.test_kis_live_reconcile_expiry import _broker_row, _ledger_row

    row = _ledger_row()
    row.idempotency_key = "submit-key-1"
    row.filled_qty = None
    row.reconciled_at = None

    class WriteSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def execute(self, statement):
            values = statement.compile().params
            for name in ("status", "lifecycle_state", "reconciled_at"):
                if name in values:
                    setattr(row, name, values[name])
            return SimpleNamespace(rowcount=1)

        async def commit(self):
            pass

    monkeypatch.setattr(kis_live_ledger, "_order_session_factory", lambda: WriteSession)
    if terminal_writer == "cancel_ack":
        monkeypatch.setattr(
            orders_modify_cancel,
            "_cancel_kis_domestic",
            AsyncMock(return_value={"success": True}),
        )
        await orders_modify_cancel.cancel_order_impl(
            row.order_no, symbol=row.symbol, market="kr"
        )
        assert row.status == "cancelled"
    else:
        monkeypatch.setattr(
            kis_live_ledger,
            "_fetch_live_daily_rows",
            AsyncMock(return_value=[_broker_row(rjct_qty="2", rmn_qty="0")]),
        )
        monkeypatch.setattr(
            kis_live_ledger,
            "now_kst",
            lambda: datetime.datetime(2026, 6, 9, 20, 5, tzinfo=KST),
        )
        monkeypatch.setattr(kis_live_ledger, "_converge_kis_proposal_rung", AsyncMock())
        await kis_live_ledger._reconcile_one_ledger_row(row, dry_run=False)
        assert row.status == "expired"
    assert row.reconciled_at is not None and row.filled_qty is None

    child = ChildSnapshot(
        child_id=1,
        idempotency_key="submit-key-1",
        request_digest="digest",
        action="submit",
        target_idempotency_key=None,
        quantity=2,
        limit_price_krw=70000,
        state=ChildState.ACCEPTED,
        refusal_reason=None,
        broker_order_id=row.order_no,
        result=None,
        created_at=NOW,
    )
    intent = intent_snapshot(account="kis_live", symbol=row.symbol, side=row.side)

    class EvidenceSession(Session):
        async def execute(self, statement):
            self.statements.append(str(statement))
            fills = [(row.order_no, 1, "websocket", NOW)] if has_fill else []
            return SimpleNamespace(tuples=lambda: SimpleNamespace(all=lambda: fills))

    session = EvidenceSession([row])
    reader = SqlLedgerEvidenceReader(lambda: session)
    result = await reader.read(intent, [child])
    assert result.orders_by_root["submit-key-1"][0].filled_qty == (
        None if has_fill else 0
    )
    assert build_reconciliation([child], result).reconciled is not has_fill
    assert "quarantined_at IS NULL" in session.statements[-1]


@pytest.mark.asyncio
async def test_live_fill_query_pins_instrument_currency_venue_and_side():
    statements = []

    async def execute(statement):
        statements.append(statement)
        return SimpleNamespace(tuples=lambda: SimpleNamespace(all=lambda: []))

    session = SimpleNamespace(execute=execute)
    await SqlLedgerEvidenceReader._executions(
        session,
        symbol="005930",
        order_days={("123", "2026-12-02")},
        account_mode="live",
        side="buy",
    )
    sql = str(statements[0])
    for column in ("instrument_type", "currency", "venue", "side", "account_mode"):
        assert f"execution_ledger.{column}" in sql


@pytest.mark.asyncio
async def test_duplicate_notices_cannot_close_a_partly_filled_live_order(monkeypatch):
    from app.services.execution_intent_gateway.query import build_reconciliation

    child = ChildSnapshot(
        child_id=1,
        idempotency_key="submit-key-1",
        request_digest="digest",
        action="submit",
        target_idempotency_key=None,
        quantity=2,
        limit_price_krw=70000,
        state=ChildState.ACCEPTED,
        refusal_reason=None,
        broker_order_id="123",
        result=None,
        created_at=NOW,
    )
    intent = intent_snapshot(account="kis_live", symbol="005930")
    row = SimpleNamespace(
        idempotency_key="submit-key-1", order_no="123", status="partial", filled_qty=1
    )
    reader = SqlLedgerEvidenceReader(lambda: Session([row]))
    key = ("123", "20261102")
    monkeypatch.setattr(
        reader, "_executions", AsyncMock(return_value=({key: 2}, {key: 1}))
    )
    evidence = await reader.read(intent, [child])
    result = build_reconciliation([child], evidence)
    assert result.reconciled and result.order is not None
    assert result.filled_qty == 1
