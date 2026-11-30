from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services import kis_live_p2_adapter as adapter
from app.services.kis_live_p2_dispatch import GATE
from app.services.kis_live_p2_evidence import KST

_NOW = datetime(2026, 12, 1, 8, 1, tzinfo=KST)


@pytest.mark.asyncio
@pytest.mark.parametrize("http_status", [200, 500])
async def test_adapter_live_buy_propagates_unproven_rejection(http_status, monkeypatch):
    # hk 7436: a tracker-labelled NOT_CREATED (HTTP <500 provider reject) is
    # a local inference, not broker proof — the adapter propagates it so the
    # leg stays pending for positive recovery instead of terminalizing.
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
        raise RuntimeError("KIS P2 submit rejected or unresolved")

    monkeypatch.setattr(order_execution, "_place_order_impl", execute)
    with pytest.raises(RuntimeError, match="submit rejected or unresolved"):
        await adapter.submit(
            signal_id="synthetic",
            symbol="005930",
            side="buy",
            account_ref="a" * 64,
            price=70_000,
            confirm=True,
            before_send=AsyncMock(),
        )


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
