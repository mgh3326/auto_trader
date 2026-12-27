"""hk 11167 — independent PostgreSQL sessions exercise the live booking lock."""

import asyncio
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, text

from app.core.db import AsyncSessionLocal, engine
from app.mcp_server.tooling import live_order_ledger as live
from app.models.review import LiveOrderLedger, Trade
from app.models.trade_journal import JournalStatus, TradeJournal
from app.models.trading import InstrumentType
from app.services.brokers.kis.mock_scalping_exec.fill_evidence import (
    FillEvidence,
    FillVerdict,
)
from app.services.execution_ledger.recorded_fills import OrderFillFacts
from tests._run_owned_database import validate_run_owned_database_url

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
validate_run_owned_database_url(engine.url)


@pytest_asyncio.fixture
async def order(monkeypatch):
    symbol = f"H11167-{uuid.uuid4().hex[:10]}"
    adapter = SimpleNamespace(fetch_evidence=AsyncMock())
    monkeypatch.setattr(live, "get_evidence_adapter", lambda broker: adapter)
    monkeypatch.setattr(live, "capture_reconcile_spot_fx", AsyncMock(return_value=None))
    monkeypatch.setattr(live, "_converge_proposal_rung", AsyncMock(return_value=None))

    async def facts(db, *, broker_quantity, **kwargs):
        return OrderFillFacts(broker_quantity, datetime.now(UTC), Decimal("0")), None

    monkeypatch.setattr(live, "load_order_fill_facts", facts)

    async def seed(broker="upbit", side="sell"):
        us = broker == "kis"
        row = LiveOrderLedger(
            trade_date=datetime.now(UTC),
            broker=broker,
            account_scope=f"{broker}_live",
            market="us" if us else "crypto",
            symbol=symbol,
            side=side,
            order_kind="limit",
            quantity=Decimal(1),
            price=Decimal(100),
            currency="USD" if us else "KRW",
            order_no=uuid.uuid4().hex,
            status="accepted",
            lifecycle_state="accepted",
        )
        async with AsyncSessionLocal() as db:
            db.add(row)
            if side == "sell":
                # Enough lots for a duplicate close to leave visible damage.
                for _ in range(2):
                    db.add(
                        TradeJournal(
                            symbol=symbol,
                            instrument_type=InstrumentType.equity_us
                            if us
                            else InstrumentType.crypto,
                            side="buy",
                            status=JournalStatus.active,
                            entry_price=Decimal(90),
                            quantity=Decimal(1),
                            amount=Decimal(90),
                            thesis="hk 11167",
                            account=broker,
                            account_type="live",
                        )
                    )
            await db.commit()
        return row

    async def reconcile(scan, quantity="1", verdict=FillVerdict.FILLED):
        adapter.fetch_evidence.return_value = FillEvidence(
            verdict, Decimal(quantity), Decimal("100"), None, verdict.value, ""
        )
        result = await live._reconcile_one_live_row(scan, dry_run=False)
        return result["action"]

    try:
        yield seed, reconcile
    finally:
        async with AsyncSessionLocal() as db:
            for model in (LiveOrderLedger, TradeJournal, Trade):
                await db.execute(delete(model).where(model.symbol == symbol))
            await db.commit()


async def state(scan):
    async with AsyncSessionLocal() as db:
        row = await db.get(LiveOrderLedger, scan.id)
        trades = (
            await db.scalars(select(Trade).where(Trade.order_id == scan.order_no))
        ).all()
        lots = (
            await db.scalars(
                select(TradeJournal).where(TradeJournal.symbol == scan.symbol)
            )
        ).all()
    return row, trades, lots


async def assert_clean(scan):
    row, trades, lots = await state(scan)
    assert row.status == row.lifecycle_state == "accepted"
    assert row.filled_qty is row.trade_id is row.journal_id is row.reconciled_at is None
    assert row.last_reconcile_detail is None
    assert not trades
    assert len(lots) == (2 if scan.side == "sell" else 0)
    assert all(lot.status == JournalStatus.active and lot.quantity == 1 for lot in lots)


async def assert_once(scan):
    row, trades, lots = await state(scan)
    assert row.status == row.lifecycle_state == "filled"
    [trade] = trades
    assert row.filled_qty == trade.quantity == 1
    assert trade.id == row.trade_id
    if scan.side == "buy":
        [lot] = lots
        assert lot.status == JournalStatus.active and lot.quantity == 1
        assert lot.trade_id == trade.id and lot.id == row.journal_id
    else:
        assert len(lots) == 2
        assert {lot.status for lot in lots} == {
            JournalStatus.active,
            JournalStatus.closed,
        }
        assert all(lot.quantity == 1 for lot in lots)


@pytest.mark.parametrize(
    "broker,side", [("upbit", "sell"), ("upbit", "buy"), ("kis", "sell")]
)
async def test_concurrent_and_late_passes_book_once(order, broker, side):
    seed, reconcile = order
    scan = await seed(broker, side)
    second = await live._load_live_ledger_row(scan.id)
    inside, release = asyncio.Event(), asyncio.Event()
    write = live._update_live_ledger_outcome

    async def pause_after_journal(**kwargs):
        inside.set()
        await release.wait()
        await write(**kwargs)

    with patch.object(live, "_update_live_ledger_outcome", pause_after_journal):
        first = asyncio.create_task(reconcile(scan))
        try:
            await asyncio.wait_for(inside.wait(), 15)
            assert await asyncio.wait_for(reconcile(second), 15) == "skipped_row_locked"
        finally:
            release.set()
            await asyncio.wait_for(first, 15)
    assert first.result() == "booked"
    assert await reconcile(second, verdict=FillVerdict.PARTIAL) == "noop_terminal"
    await assert_once(scan)


@pytest.mark.parametrize("side", ["buy", "sell"])
async def test_skip_then_retry_after_unlock(order, side):
    seed, reconcile = order
    scan = await seed(side=side)
    async with AsyncSessionLocal() as holder:
        await holder.get(LiveOrderLedger, scan.id, with_for_update=True)
        assert await asyncio.wait_for(reconcile(scan), 15) == "skipped_row_locked"
        await holder.rollback()
    await assert_clean(scan)
    assert await reconcile(scan) == "booked"
    await assert_once(scan)


async def test_old_snapshot_and_broker_contradiction(order):
    seed, reconcile = order
    scan = await seed()
    assert await reconcile(scan, verdict=FillVerdict.PARTIAL) == "booked"
    assert await reconcile(scan, "0.5", FillVerdict.PARTIAL) == "noop_stale_evidence"
    current, _, _ = await state(scan)
    assert current.status == "partial" and current.filled_qty == 1
    assert current.last_reconcile_detail is None
    assert await reconcile(current, "0.5", FillVerdict.PARTIAL) == "noop_stale_evidence"
    flagged, _, _ = await state(scan)
    assert flagged.last_reconcile_detail["reason_code"] == "evidence_contradiction"
    assert flagged.status == "partial" and flagged.filled_qty == 1
    assert flagged.reconciled_at == current.reconciled_at
    assert await reconcile(scan) == "noop_already_booked"
    await assert_once(scan)


class ProcessDied(BaseException):
    """Bypass ordinary exception handlers after journal writes."""


@pytest.mark.parametrize(
    "side,step,error",
    [
        ("buy", "_save_order_fill", RuntimeError),
        ("buy", "_link_journal_to_fill", RuntimeError),
        ("buy", "_update_live_ledger_outcome", RuntimeError),
        ("sell", "_update_live_ledger_outcome", RuntimeError),
        ("sell", "_update_live_ledger_outcome", ProcessDied),
        ("buy", "_update_live_ledger_outcome", ProcessDied),
    ],
)
async def test_failure_rolls_back_before_replay(order, side, step, error):
    seed, reconcile = order
    scan = await seed(side=side)
    real = getattr(live, step)

    async def fail(**kwargs):
        if step in ("_save_order_fill", "_link_journal_to_fill"):
            # Fail inside the helper, exercising its caller-session error path.
            with patch.object(
                kwargs["db"], "execute", side_effect=error("interrupted")
            ):
                await real(**kwargs)
            pytest.fail("booking helper swallowed the write error")
        await real(**kwargs)
        await kwargs["db"].flush()
        raise error("interrupted")

    with patch.object(live, step, fail), pytest.raises(error, match="interrupted"):
        await reconcile(scan)
    await assert_clean(scan)
    assert await reconcile(scan) == "booked"
    await assert_once(scan)


async def test_deadlock_after_close_is_retryable(order):
    seed, reconcile = order
    scan = await seed()

    async def deadlock(*, db, **kwargs):
        await db.execute(
            text("DO $$ BEGIN RAISE EXCEPTION USING ERRCODE = '40P01'; END $$")
        )

    with patch.object(live, "_update_live_ledger_outcome", deadlock):
        assert await reconcile(scan) == "deferred_transient_retryable"
    await assert_clean(scan)
    assert await reconcile(scan) == "booked"
    await assert_once(scan)
