from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import kis_live_p2_adapter as adapter
from app.services.kis_live_p2_dispatch import GATE
from app.services.kis_live_p2_evidence import KST

_NOW = datetime(2026, 12, 1, 8, 1, tzinfo=KST)


@pytest.mark.asyncio
@pytest.mark.parametrize(("http_status", "proven"), [(200, True), (500, False)])
async def test_adapter_live_buy_passes_journal_guard_and_tracks_outcome(
    http_status, proven, monkeypatch
):
    from app.mcp_server.tooling import order_execution, orders_kis_variants
    from app.mcp_server.tooling.order_journal import _validate_buy_journal_requirements

    monkeypatch.setenv(GATE, "true")
    monkeypatch.setattr(
        order_execution.settings, "order_approval_hash_mode", "required"
    )
    monkeypatch.setattr(
        orders_kis_variants,
        "_check_toss_warnings_for_kis_buy",
        AsyncMock(return_value=SimpleNamespace(ok=True)),
    )

    async def execute(**order):
        _validate_buy_journal_requirements(
            side=order["side"],
            dry_run=order["dry_run"],
            thesis=order.get("thesis"),
            strategy=order.get("strategy"),
        )
        if order["dry_run"]:
            return {"success": True, "approval_hash": "synthetic"}
        assert order["approval_hash"] == "synthetic"
        tracker = order["send_outcome"]
        tracker.mark_dispatched()
        tracker.mark_http_response(http_status)
        tracker.mark_provider_rejected()
        return {"success": False}

    monkeypatch.setattr(order_execution, "_place_order_impl", execute)
    result = await adapter.submit(
        signal_id="synthetic",
        symbol="005930",
        side="buy",
        account_ref="a" * 64,
        price=70_000,
        confirm=True,
        before_send=AsyncMock(),
    )
    assert result["proven_not_created"] is proven
    assert result["confirmed_accepted"] is False


@pytest.mark.asyncio
async def test_daily_orders_uses_exact_kst_claim_date_and_bound_account(monkeypatch):
    from app.services.brokers import kis

    history = AsyncMock(return_value=[])
    monkeypatch.setattr(
        kis, "KISClient", lambda: SimpleNamespace(inquire_daily_order_domestic=history)
    )
    await adapter.daily_orders("005930", _NOW, "a" * 64)
    history.assert_awaited_once_with(
        start_date="20261201",
        end_date="20261201",
        stock_code="005930",
        require_complete=True,
        p2_account_ref="a" * 64,
    )


def test_p2_reconcile_uses_original_trade_day_after_backfill():
    from app.mcp_server.tooling.kis_live_ledger import _order_date_kst

    row = SimpleNamespace(
        strategy="kis_live_p2_nxt",
        created_at=_NOW.replace(day=2),
        trade_date=_NOW,
    )
    assert _order_date_kst(row) == _NOW.date()
    row.strategy = "existing_kis"
    assert _order_date_kst(row) == _NOW.replace(day=2).date()


@pytest.mark.asyncio
async def test_confirmed_readback_repairs_missing_legacy_branch(monkeypatch):
    from contextlib import asynccontextmanager

    from app.mcp_server.tooling import kis_live_ledger
    from app.services.kis_live_p2_evidence import BrokerOrderIdentity, OrderClaim

    row = SimpleNamespace(krx_fwdg_ord_orgno=None)

    class Session:
        @asynccontextmanager
        async def begin(self):
            yield

        async def scalar(self, query):
            compiled = query.compile()
            assert "FOR UPDATE" in str(compiled)
            assert "claim" in compiled.params.values()
            assert _NOW.date() in [
                value.date()
                for value in compiled.params.values()
                if isinstance(value, datetime)
            ]
            return row

    @asynccontextmanager
    async def factory():
        yield Session()

    monkeypatch.setattr(kis_live_ledger, "_order_session_factory", lambda: factory)
    claim = OrderClaim("claim", "005930", "buy", 70000, _NOW, _NOW)
    identity = BrokerOrderIdentity("0000000001", "99999")
    assert await adapter.owns_pilot_order(
        claim=claim, identity=identity, repair_branch=True
    )
    assert row.krx_fwdg_ord_orgno == "99999"
    row.krx_fwdg_ord_orgno = "other"
    assert not await adapter.owns_pilot_order(
        claim=claim, identity=identity, repair_branch=True
    )


def test_downgrade_locks_and_checks_nonempty_journal_before_drop():
    from pathlib import Path
    from runpy import run_path
    from unittest.mock import patch

    target = (
        Path(__file__).parents[4]
        / "alembic/versions/20261129_hk7373_kis_live_p2_nxt.py"
    )
    downgrade = run_path(str(target))["downgrade"]
    operations = []
    op = SimpleNamespace(
        execute=lambda statement: operations.append(statement),
        drop_table=lambda *args, **kwargs: operations.append("drop"),
    )

    with patch.dict(downgrade.__globals__, {"op": op}):
        downgrade()

    assert operations[0].startswith("LOCK TABLE")
    assert "IF EXISTS (SELECT 1" in operations[1]
    assert "RAISE EXCEPTION" in operations[1]
    assert operations[2] == "drop"


@pytest.mark.asyncio
async def test_confirmed_recovery_backfills_missing_live_ledger_row(monkeypatch):
    from contextlib import asynccontextmanager

    from sqlalchemy.dialects import postgresql

    from app.mcp_server.tooling import kis_live_ledger
    from app.services.kis_live_p2_evidence import BrokerOrderIdentity, OrderClaim

    async def execute(statement):
        assert statement.table.name == "kis_live_order_ledger"
        assert statement.table.schema == "review"
        values = statement.compile(dialect=postgresql.dialect()).params
        assert {
            key: values[key]
            for key in (
                "trade_date",
                "symbol",
                "side",
                "quantity",
                "price",
                "amount",
                "order_no",
                "order_time",
                "krx_fwdg_ord_orgno",
                "status",
                "account_mode",
                "strategy",
                "idempotency_key",
                "raw_response",
                "indicators_snapshot",
            )
        } == {
            "trade_date": _NOW,
            "symbol": "005930",
            "side": "buy",
            "quantity": 14,
            "price": 70_000,
            "amount": 980_000,
            "order_no": "0000000001",
            "order_time": "080100",
            "krx_fwdg_ord_orgno": "99999",
            "status": "accepted",
            "account_mode": "kis_live",
            "strategy": "kis_live_p2_nxt",
            "idempotency_key": "claim",
            "raw_response": {
                "broker_exchange": "NXT",
                "evidence": "daily_order_readback",
            },
            "indicators_snapshot": None,
        }
        return SimpleNamespace(inserted_primary_key=(42,))

    @asynccontextmanager
    async def transaction():
        yield

    db = SimpleNamespace(
        begin=transaction,
        scalar=AsyncMock(return_value=None),
        execute=AsyncMock(side_effect=execute),
        commit=AsyncMock(),
    )

    @asynccontextmanager
    async def factory():
        yield db

    monkeypatch.setattr(kis_live_ledger, "_order_session_factory", lambda: factory)
    assert await adapter.ensure_order_ledger(
        claim=OrderClaim("claim", "005930", "buy", 70_000, _NOW, _NOW, quantity=14),
        identity=BrokerOrderIdentity("0000000001", "99999"),
        order_time="080100",
    )
    db.scalar.assert_awaited_once()
    db.execute.assert_awaited_once()
    db.commit.assert_awaited_once()
