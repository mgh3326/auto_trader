"""hk 8471 — order requests against the run-owned test database (runs in CI).

What the fake-session tests cannot prove: the plan read, the one proposal writer
and the board publication agree on a real schema; the request, proposal and
result rows land atomically and replay; concurrent calls with one request id
create one proposal; the tables reject rewrites; the stored quote statements
match the real candle tables. No broker surface is reached.
"""

from __future__ import annotations

import asyncio
import importlib.util
import uuid
from collections.abc import AsyncIterator
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import AsyncSessionLocal, engine
from app.services.level_plans import rules
from app.services.level_plans import store as level_store
from app.services.level_plans.producer import MarketPlans
from app.services.order_proposals import OrderProposalsService
from app.services.order_proposals import dispatch as dispatch_module
from app.services.order_proposals.approval_window import (
    ApprovalWindowCode,
    ApprovalWindowDecision,
)
from app.services.order_requests import quote as quote_reader
from app.services.order_requests import service
from app.services.order_requests import store as request_store
from app.services.order_requests.vocabulary import OrderRequestRefused
from app.services.trader_page.approval_inbox import TraderApprovalInboxService
from tests._run_owned_database import validate_run_owned_database_url
from tests.services.order_proposals.order_request_support import (
    STRATEGY,
    MockSendSpy,
    command,
)

validate_run_owned_database_url(engine.url)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

VERSIONS = Path(__file__).resolve().parents[3] / "alembic/versions"


def _load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(
        f"hk8471_{name[:-3]}", VERSIONS / name
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _upgrade(sync_conn: Any, name: str) -> None:
    with Operations.context(MigrationContext.configure(sync_conn)):
        _load(name).upgrade()


@pytest_asyncio.fixture(autouse=True)
async def _tables() -> AsyncIterator[None]:
    """The request tables are migration-owned (no ORM model): create them from
    the migration itself, so the real CHECKs and triggers are under test.

    What this fixture creates it drops again, so a later test that runs the
    migration on the same database starts clean.
    """
    async with engine.begin() as conn:
        created = (
            await conn.execute(text("SELECT to_regclass('review.order_requests')"))
        ).scalar() is None
        if created:
            await conn.run_sync(_upgrade, "20261205_hk8471_order_requests.py")
    yield
    if created:
        async with engine.begin() as conn:
            for statement in (
                "DROP TABLE review.order_request_results",
                "DROP TABLE review.order_requests",
                "DROP FUNCTION review.reject_order_request_mutation()",
            ):
                await conn.execute(text(statement))


@pytest.fixture
def open_window(monkeypatch):
    """The approval window reads calendars and brokers; stand it in as open."""

    async def allowed(group, *, now_fn, **kwargs):
        return ApprovalWindowDecision(
            code=ApprovalWindowCode.ALLOW,
            observed_at=now_fn(),
            valid_until=group.valid_until,
            policy_stamp="test-stamp",
            market=group.market,
            account_mode=group.account_mode,
            action="place",
            order_type="limit",
            evidence=None,
            detail=None,
        )

    monkeypatch.setattr(dispatch_module, "evaluate_approval_window_boundary", allowed)


def _symbol() -> str:
    return "R" + uuid.uuid4().hex[:5].upper()


def _request_id() -> str:
    return "req-" + uuid.uuid4().hex


async def _store_plan(symbol: str, now: datetime, *, extra_quantity: int = 0) -> int:
    bars = tuple(
        rules.Bar(
            time=now - timedelta(days=40 - index),
            open=Decimal("100000") + index * Decimal("500"),
            high=Decimal("100600") + index * Decimal("500"),
            low=Decimal("99400") + index * Decimal("500"),
            close=Decimal("100000") + index * Decimal("500"),
        )
        for index in range(40)
    )
    built = rules.build_plan(
        rules.PlanRequest(
            market="kr",
            symbol=symbol,
            bars=bars,
            cutoff=now,
            observed_at=now,
            expires_at=now + timedelta(days=7),
        )
    )
    assert built.state == "active" and built.quantity is not None
    plan = replace(built, mock_only=False, quantity=built.quantity + extra_quantity)
    batch = MarketPlans(
        market="kr",
        observed_at=now,
        cutoff_at=now,
        session_date=now.date(),
        rules_version="level-plan-v1",
        params={"top_n": 20},
        watchlist_state="present",
        warnings=(),
        plans=(plan,),
        inputs={symbol: {"bars": {"count": 40}}},
    )
    async with AsyncSessionLocal() as session:
        batch_id = await level_store.insert_batch(session, batch)
        plan_id = await session.scalar(
            text("SELECT id FROM public.level_plans WHERE batch_id = :batch"),
            {"batch": batch_id},
        )
        await session.commit()
    return int(plan_id)


def _deps(now: datetime, **overrides: Any) -> service.Deps:
    return replace(
        service.default_deps(),
        now=lambda: now,
        board_enabled=lambda: True,
        proposals_enabled=lambda: True,
        **overrides,
    )


async def _count(sql: str, params: dict) -> int:
    async with AsyncSessionLocal() as session:
        return int(await session.scalar(text(sql), params))


async def _proposals(symbol: str) -> int:
    return await _count(
        "SELECT count(*) FROM review.order_proposals WHERE symbol = :symbol",
        {"symbol": symbol},
    )


async def _expire(proposal_id: str, now: datetime) -> None:
    async with AsyncSessionLocal() as session:
        await OrderProposalsService(session).expire_mutable_rungs_if_needed(
            uuid.UUID(proposal_id), now=now + timedelta(days=30)
        )
        await session.commit()


async def test_a_live_request_creates_one_published_board_proposal(open_window) -> None:
    now = datetime.now(UTC)
    symbol, request_id = _symbol(), _request_id()
    plan_id = await _store_plan(symbol, now)
    deps = _deps(now + timedelta(seconds=1))

    body = await service.create(command(plan_id, "kis_live", request_id), deps=deps)

    assert body["outcome"] == "pending_operator_approval"
    proposal_id = body["proposal_id"]
    async with AsyncSessionLocal() as session:
        group, rungs = await OrderProposalsService(session).get_proposal(
            uuid.UUID(proposal_id)
        )
        assert group.approval_channel == "board"
        assert (group.account_mode, group.market) == ("kis_live", "equity_kr")
        assert group.strategy == STRATEGY
        assert group.approval_nonce and group.approval_nonce_used_at is None
        (rung,) = rungs
        assert rung.state == "pending_approval"
        assert rung.limit_price == Decimal(body["order"]["limit_price"])
        assert rung.broker_order_id is None
        item = await TraderApprovalInboxService(
            session, now=now + timedelta(seconds=2)
        ).get_item(uuid.UUID(proposal_id))
        assert item is not None
        stored = await request_store.read_request(session, request_id)
    assert stored is not None
    assert (stored.account, stored.outcome) == (
        "kis_live",
        "pending_operator_approval",
    )

    replay = await service.create(command(plan_id, "kis_live", request_id), deps=deps)

    assert replay == {**body, "replayed": True}
    assert await _proposals(symbol) == 1
    await _expire(proposal_id, now)


async def test_concurrent_requests_with_one_id_create_one_proposal(open_window) -> None:
    now = datetime.now(UTC)
    symbol, request_id = _symbol(), _request_id()
    plan_id = await _store_plan(symbol, now)
    deps = _deps(now + timedelta(seconds=1))

    bodies = await asyncio.gather(
        *(
            service.create(command(plan_id, "kis_live", request_id), deps=deps)
            for _ in range(2)
        )
    )

    assert sorted(body["replayed"] for body in bodies) == [False, True]
    assert len({body["proposal_id"] for body in bodies}) == 1
    assert await _proposals(symbol) == 1
    await _expire(bodies[0]["proposal_id"], now)


async def test_a_failed_request_write_leaves_no_proposal() -> None:
    now = datetime.now(UTC)
    symbol, request_id = _symbol(), _request_id()
    plan_id = await _store_plan(symbol, now)

    class Failing:
        lock_request = staticmethod(request_store.lock_request)
        read_request = staticmethod(request_store.read_request)

        @staticmethod
        async def insert_request(db, request):
            raise RuntimeError("write failed")

    with pytest.raises(RuntimeError):
        await service.create(
            command(plan_id, "kis_live", request_id),
            deps=_deps(now, store=Failing()),
        )

    assert await _proposals(symbol) == 0


async def test_a_newer_plan_version_is_refused_without_any_row() -> None:
    now = datetime.now(UTC)
    symbol, request_id = _symbol(), _request_id()
    old = await _store_plan(symbol, now)
    await _store_plan(symbol, now + timedelta(seconds=1), extra_quantity=1)

    with pytest.raises(OrderRequestRefused) as caught:
        await service.create(
            command(old, "kis_live", request_id),
            deps=_deps(now + timedelta(seconds=2)),
        )

    assert caught.value.code == "plan_superseded"
    assert await _proposals(symbol) == 0
    async with AsyncSessionLocal() as session:
        assert await request_store.read_request(session, request_id) is None


async def test_a_mock_request_stores_one_claim_and_result_and_is_append_only() -> None:
    now = datetime.now(UTC)
    symbol, request_id = _symbol(), _request_id()
    plan_id = await _store_plan(symbol, now)
    mock_send = MockSendSpy(("accepted", {"client_order_id": "x"}))
    deps = _deps(now + timedelta(seconds=1), mock_send=mock_send)

    body = await service.create(command(plan_id, "kis_mock", request_id), deps=deps)
    replay = await service.create(command(plan_id, "kis_mock", request_id), deps=deps)

    assert body["outcome"] == "accepted"
    assert replay == {**body, "replayed": True}
    assert mock_send.sends == 1
    assert await _proposals(symbol) == 0
    for statement in (
        "UPDATE review.order_requests SET symbol = 'X' WHERE request_id = :id",
        "DELETE FROM review.order_request_results WHERE request_id = :id",
    ):
        async with AsyncSessionLocal() as session:
            with pytest.raises(DBAPIError, match="append-only"):
                await session.execute(text(statement), {"id": request_id})
    async with AsyncSessionLocal() as session:
        with pytest.raises(DBAPIError):
            await request_store.insert_result(
                session,
                request_id=request_id,
                kind="mock_send",
                outcome="rejected",
                detail={},
            )


def _create_table_sql(migration_file: str, table: str) -> str:
    migration = _load(migration_file)
    captured: list[str] = []
    migration.op = SimpleNamespace(
        execute=lambda sql: captured.append(str(sql)),
        create_table=lambda *a, **k: None,
        create_index=lambda *a, **k: None,
    )
    migration.upgrade()
    (ddl,) = [s for s in captured if f"CREATE TABLE {table} (" in s]
    return ddl


async def test_the_stored_quote_statements_read_the_real_candle_tables() -> None:
    now = datetime(2031, 3, 4, 1, 0, tzinfo=UTC)
    async with engine.connect() as connection:
        try:
            await connection.execute(text("CREATE SCHEMA IF NOT EXISTS research"))
            for table in ("research.us_candles_1m", "research.kr_candles_1m"):
                await connection.execute(text(f"DROP TABLE IF EXISTS {table} CASCADE"))
            await connection.execute(
                text(
                    _create_table_sql(
                        "20260803_research_kr_candles.py", "research.kr_candles_1m"
                    )
                )
            )
            for step in (
                "20261124_hk6145_session_minutes.py",
                "20261125_hk6322_us_toss_venue.py",
            ):
                await connection.run_sync(_upgrade, step)
            session = AsyncSession(
                bind=connection, join_transaction_mode="create_savepoint"
            )
            for minute, close, batch in (
                (3, 70100, "session-minutes-kr-1"),
                (1, 99999, "backfill-1"),
            ):
                await session.execute(
                    text(
                        "INSERT INTO research.kr_candles_1m (time_utc, "
                        "session_date_kst, symbol, venue, session_segment, source, "
                        "open, high, low, close, volume, value, retrieved_at, "
                        "batch_id) VALUES (:t, :d, 'Z84710', 'KRX', 'KRX_REGULAR', "
                        "'KIS', :c, :c, :c, :c, 1, NULL, :r, :b)"
                    ),
                    {
                        "t": now - timedelta(minutes=minute),
                        "d": date(2031, 3, 4),
                        "c": close,
                        "r": now - timedelta(seconds=30),
                        "b": batch,
                    },
                )
            kr, kr_reason = await quote_reader.read_stored_quote(
                session, market="kr", symbol="Z84710", now=now
            )
            instrument = await session.scalar(
                text(
                    "INSERT INTO public.crypto_instruments (venue, product, "
                    "venue_symbol, base_asset, quote_asset, status) VALUES "
                    "('upbit', 'spot', 'KRW-HK8471', 'HK8471', 'KRW', 'active') "
                    "RETURNING id"
                )
            )
            await session.execute(
                text(
                    "INSERT INTO public.crypto_candles_1m (instrument_id, time, "
                    "open, high, low, close, base_volume, is_closed, source, "
                    "ingested_at) VALUES (:i, :t, 5, 5, 5, 5, 1, TRUE, 'upbit', :r)"
                ),
                {"i": instrument, "t": now - timedelta(minutes=2), "r": now},
            )
            upbit, upbit_reason = await quote_reader.read_stored_quote(
                session, market="upbit", symbol="KRW-HK8471", now=now
            )
            us, us_reason = await quote_reader.read_stored_quote(
                session, market="us", symbol="Z84710", now=now
            )
            await session.close()
        finally:
            await connection.rollback()
    assert kr_reason is None and kr is not None
    assert (kr["price"], kr["venue"]) == ("70100", "KRX")
    assert upbit_reason is None and upbit is not None
    assert upbit["price"] == "5"
    assert (us, us_reason) == (None, "no_recent_stored_quote")
