"""hk 7902 — every KIS reconcile-run reader is market-aware (CI test DB only).

A KIS run may cover one market (``notes`` marker ``markets=kr|us|kr,us``).
A KR-only success must never make US coverage/freshness true and vice versa;
a row without the marker is legacy and counts for both. Timestamps sit in
2100 so this file's runs are always "latest" and every row is deleted after.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.execution_ledger import ExecutionLedgerReconcileRun
from app.models.review import LiveOrderLedger
from app.services.daily_loss_monitor.accounts import ACCOUNTS
from app.services.daily_loss_monitor.reader import _reconcile_fresh
from app.services.execution_ledger.kis_lots import (
    PositionRef,
    load_kis_live_kr_lot_blocks,
    load_kis_live_us_lot_blocks,
)
from app.services.execution_ledger.repository import ExecutionLedgerRepository
from app.services.kis_us_inference_expiry_service import preview
from app.services.order_proposals.kis_leftover_inference_service import (
    KisLeftoverInferenceService,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

NOW = datetime(2100, 6, 10, 5, 30, tzinfo=UTC)


def _run(
    notes: str | None,
    *,
    broker: str = "kis",
    finished_ago: timedelta = timedelta(minutes=10),
    error_summary: str | None = None,
    window_start: datetime | None = None,
    window_end: datetime | None = None,
) -> ExecutionLedgerReconcileRun:
    started = NOW - finished_ago - timedelta(minutes=1)
    return ExecutionLedgerReconcileRun(
        run_id=uuid.uuid4(),
        broker=broker,
        window_start=window_start or started - timedelta(hours=24),
        window_end=window_end or started,
        started_at=started,
        finished_at=NOW - finished_ago,
        dry_run=False,
        error_summary=error_summary,
        notes=notes,
    )


async def _with_runs(db_session: AsyncSession, runs: list[ExecutionLedgerReconcileRun]):
    db_session.add_all(runs)
    await db_session.commit()
    return [r.run_id for r in runs]


async def _cleanup(db_session: AsyncSession, run_ids: list[uuid.UUID]) -> None:
    await db_session.rollback()
    await db_session.execute(
        delete(ExecutionLedgerReconcileRun).where(
            ExecutionLedgerReconcileRun.run_id.in_(run_ids)
        )
    )
    await db_session.commit()


# ------------------------------------------------------------ repository


async def test_repository_kr_only_success_is_kr_fresh_and_us_missing(db_session):
    kr = _run("markets=kr")
    ids = await _with_runs(db_session, [kr])
    try:
        repo = ExecutionLedgerRepository(db_session)
        assert (await repo.latest_run_per_broker(("kr",)))["kis"].run_id == kr.run_id
        assert "kis" not in await repo.latest_run_per_broker(("us",))
        # default / both markets: a KR-only success does not make KIS fresh
        assert "kis" not in await repo.latest_run_per_broker()
    finally:
        await _cleanup(db_session, ids)


async def test_repository_legacy_row_without_marker_counts_for_both(db_session):
    legacy = _run(None)
    ids = await _with_runs(db_session, [legacy])
    try:
        repo = ExecutionLedgerRepository(db_session)
        for markets in (("kr",), ("us",), ("kr", "us")):
            latest = await repo.latest_run_per_broker(markets)
            assert latest["kis"].run_id == legacy.run_id
    finally:
        await _cleanup(db_session, ids)


async def test_repository_picks_latest_per_market_and_combines_to_the_older(
    db_session,
):
    kr_new = _run("markets=kr", finished_ago=timedelta(minutes=5))
    us_old = _run("markets=us", finished_ago=timedelta(minutes=50))
    us_failed = _run(
        "markets=us", finished_ago=timedelta(minutes=1), error_summary="boom"
    )
    ids = await _with_runs(db_session, [kr_new, us_old, us_failed])
    try:
        repo = ExecutionLedgerRepository(db_session)
        assert (await repo.latest_run_per_broker(("kr",)))["kis"].run_id == (
            kr_new.run_id
        )
        # the failed (newer) US run is ignored
        assert (await repo.latest_run_per_broker(("us",)))["kis"].run_id == (
            us_old.run_id
        )
        # both markets: the older covering run bounds freshness
        assert (await repo.latest_run_per_broker())["kis"].run_id == us_old.run_id
    finally:
        await _cleanup(db_session, ids)


async def test_repository_upbit_runs_are_independent_of_kis_scope(db_session):
    upbit = _run("markets=crypto", broker="upbit")
    ids = await _with_runs(db_session, [upbit])
    try:
        latest = await ExecutionLedgerRepository(db_session).latest_run_per_broker(
            ("us",)
        )
        assert latest["upbit"].run_id == upbit.run_id
        assert "kis" not in latest
    finally:
        await _cleanup(db_session, ids)


# ------------------------------------------------------ kis_lots freshness


async def test_kis_lots_kr_only_success_is_kr_fresh_and_us_stale(db_session):
    ids = await _with_runs(db_session, [_run("markets=kr")])
    try:
        kr = await load_kis_live_kr_lot_blocks(
            db_session, [PositionRef("T7902K", Decimal("1"))], now=NOW
        )
        us = await load_kis_live_us_lot_blocks(
            db_session, [PositionRef("T7902U", Decimal("1"))], now=NOW
        )
        assert kr["T7902K"]["freshness"]["state"] == "fresh"
        assert us[0]["freshness"]["state"] != "fresh"
    finally:
        await _cleanup(db_session, ids)


async def test_kis_lots_us_only_success_is_us_fresh_and_kr_stale(db_session):
    ids = await _with_runs(db_session, [_run("markets=us")])
    try:
        kr = await load_kis_live_kr_lot_blocks(
            db_session, [PositionRef("T7902K", Decimal("1"))], now=NOW
        )
        us = await load_kis_live_us_lot_blocks(
            db_session, [PositionRef("T7902U", Decimal("1"))], now=NOW
        )
        assert kr["T7902K"]["freshness"]["state"] != "fresh"
        assert us[0]["freshness"]["state"] == "fresh"
    finally:
        await _cleanup(db_session, ids)


async def test_kis_lots_legacy_row_is_fresh_for_both(db_session):
    ids = await _with_runs(db_session, [_run(None)])
    try:
        kr = await load_kis_live_kr_lot_blocks(
            db_session, [PositionRef("T7902K", Decimal("1"))], now=NOW
        )
        us = await load_kis_live_us_lot_blocks(
            db_session, [PositionRef("T7902U", Decimal("1"))], now=NOW
        )
        assert kr["T7902K"]["freshness"]["state"] == "fresh"
        assert us[0]["freshness"]["state"] == "fresh"
    finally:
        await _cleanup(db_session, ids)


# ------------------------------------------------- daily loss monitor reader

_DAY_START = NOW - timedelta(hours=14)


async def _fresh(db_session, account: str) -> bool:
    return await _reconcile_fresh(db_session, ACCOUNTS[account], NOW, _DAY_START)


async def test_daily_loss_kr_only_success_is_kr_fresh_us_stale(db_session):
    ids = await _with_runs(
        db_session,
        [_run("markets=kr", window_start=_DAY_START - timedelta(hours=1))],
    )
    try:
        assert await _fresh(db_session, "kis_live_kr") is True
        assert await _fresh(db_session, "kis_live_us") is False
    finally:
        await _cleanup(db_session, ids)


async def test_daily_loss_us_only_success_is_us_fresh_kr_stale(db_session):
    ids = await _with_runs(
        db_session,
        [_run("markets=us", window_start=_DAY_START - timedelta(hours=1))],
    )
    try:
        assert await _fresh(db_session, "kis_live_us") is True
        assert await _fresh(db_session, "kis_live_kr") is False
    finally:
        await _cleanup(db_session, ids)


async def test_daily_loss_legacy_row_counts_for_both_and_window_rule_holds(
    db_session,
):
    covering = _run(None, window_start=_DAY_START - timedelta(hours=1))
    ids = await _with_runs(db_session, [covering])
    try:
        assert await _fresh(db_session, "kis_live_kr") is True
        assert await _fresh(db_session, "kis_live_us") is True
    finally:
        await _cleanup(db_session, ids)
    # window/cutoff rules unchanged: a window starting after the day start fails
    late = _run("markets=kr", window_start=_DAY_START + timedelta(hours=1))
    ids = await _with_runs(db_session, [late])
    try:
        assert await _fresh(db_session, "kis_live_kr") is False
    finally:
        await _cleanup(db_session, ids)


# ------------------------------------------ #1112 leftover inference coverage

_ACCEPT_AT = datetime(2100, 6, 9, 1, 0, tzinfo=UTC)


async def test_leftover_inference_covering_runs_are_kr_scoped(db_session):
    def run(notes):
        return _run(
            notes,
            window_start=_ACCEPT_AT - timedelta(hours=1),
            window_end=_ACCEPT_AT + timedelta(hours=30),
        )

    kr, us, both, legacy = (
        run("markets=kr"),
        run("markets=us"),
        run("markets=kr,us"),
        (run(None)),
    )
    ids = await _with_runs(db_session, [kr, us, both, legacy])
    try:
        service = KisLeftoverInferenceService(db_session)
        covering = await service._covering_runs(_ACCEPT_AT)
        # kr, kr+us and the legacy row count; the US-only run does not
        assert len(covering) == 3
    finally:
        await _cleanup(db_session, ids)


# ---------------------------------------- hk 4178 US inference expiry coverage


async def test_us_inference_expiry_coverage_is_us_scoped(db_session):
    accepted = datetime(2020, 1, 2, 15, tzinfo=UTC)
    calls = 0

    async def eligible_for(notes: str | None) -> bool:
        # The outer transaction is never committed, so rows from earlier calls
        # stay visible; give every call its own order number.
        nonlocal calls
        calls += 1
        connection = await db_session.connection()
        async with AsyncSession(
            bind=connection,
            join_transaction_mode="create_savepoint",
            expire_on_commit=False,
        ) as session:
            order = LiveOrderLedger(
                trade_date=accepted,
                broker="kis",
                account_scope="kis_live",
                market="us",
                symbol=f"TEST7902{calls}",
                side="buy",
                order_kind="limit",
                currency="USD",
                order_no=f"test7902{calls}",
                order_time="000000",
                status="accepted",
                lifecycle_state="accepted",
            )
            session.add(order)
            session.add(
                ExecutionLedgerReconcileRun(
                    run_id=uuid.uuid4(),
                    broker="kis",
                    window_start=accepted - timedelta(days=1),
                    window_end=accepted + timedelta(days=2),
                    finished_at=accepted + timedelta(days=3),
                    dry_run=False,
                    notes=notes,
                )
            )
            await session.commit()
            plan = await preview(session)
            result = any(p["eligible"] and p["ledger_id"] == order.id for p in plan)
            await session.rollback()
            return result

    assert await eligible_for("markets=kr") is False
    assert await eligible_for("markets=us") is True
    assert await eligible_for("markets=kr,us") is True
    assert await eligible_for(None) is True
