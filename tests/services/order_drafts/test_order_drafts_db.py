"""hk 8543 — the draft store round trip (CI database only).

Runs the migration upgrade/downgrade/upgrade inside one rolled-back transaction
on the pytest-owned database, then saves several drafts and asserts the append
rules, the version/event algebra and the zero-side-effect promise. Local runs
skip this file; CI owns PostgreSQL.
"""

from __future__ import annotations

import importlib.util
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.order_drafts import service
from app.services.order_drafts.vocabulary import DraftCommand, OrderDraftRefused

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

REPO = Path(__file__).resolve().parents[3]
MIGRATIONS = REPO / "alembic" / "versions"
DRAFT_MIGRATION = "20261207_hk8543_order_drafts"
REQUEST_MIGRATION = "20261205_hk8471_order_requests"
DRAFTS = "review.order_drafts"
EVENTS = "review.order_draft_events"

NOW = datetime(2026, 12, 7, 9, 0, tzinfo=UTC)
LATER = NOW + timedelta(days=7)

#: Every order-side table a draft save must never touch.
ORDER_TABLES = (
    "review.order_proposals",
    "review.order_send_intents",
    "review.execution_intents",
    "review.execution_child_requests",
    "review.order_requests",
    "review.order_request_results",
    "review.kis_mock_order_ledger",
    "review.kis_futures_mock_order_ledger",
    "review.kiwoom_mock_order_ledger",
    "review.alpaca_paper_order_ledger",
    "public.binance_demo_order_ledger",
    "review.mock_strategy_orders",
)


def _run_step(sync_conn, step: str, revision: str = DRAFT_MIGRATION) -> None:
    spec = importlib.util.spec_from_file_location(
        revision, MIGRATIONS / f"{revision}.py"
    )
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    with Operations.context(MigrationContext.configure(sync_conn)):
        getattr(migration, step)()


@pytest_asyncio.fixture
async def conn():
    from app.core.db import engine
    from tests._run_owned_database import validate_run_owned_database_url

    validate_run_owned_database_url(engine.url)
    async with engine.connect() as connection:
        try:
            await connection.execute(text("CREATE SCHEMA IF NOT EXISTS review"))
            # The other side-effect tables come from the shared ORM bootstrap.
            if (
                await connection.scalar(
                    text("SELECT to_regclass('review.order_requests')")
                )
                is None
            ):
                await connection.run_sync(_run_step, "upgrade", REQUEST_MIGRATION)
            await connection.execute(text(f"DROP TABLE IF EXISTS {EVENTS} CASCADE"))
            await connection.execute(text(f"DROP TABLE IF EXISTS {DRAFTS} CASCADE"))
            await connection.execute(
                text("DROP FUNCTION IF EXISTS review.reject_order_draft_mutation()")
            )
            yield connection
        finally:
            await connection.rollback()


def command(**overrides: Any) -> DraftCommand:
    base: dict[str, Any] = {
        "draft_key": "draft-0001",
        "kind": "buy",
        "account_mode": "kis_live",
        "market": "kr",
        "symbol": "005930",
        "session": "krx_regular",
        "side": "buy",
        "valid_until": LATER,
        "created_by": "dots",
        "limit_price": "70000",
        "quantity": "10",
    }
    return DraftCommand(**{**base, **overrides})


async def _counts(session: AsyncSession) -> dict[str, int]:
    result: dict[str, int] = {}
    for table in ORDER_TABLES:
        result[table] = int(
            (await session.execute(text(f"SELECT count(*) FROM {table}"))).scalar_one()
        )
    return result


async def test_round_trip_append_rules_versions_and_zero_side_effects(conn) -> None:
    # An empty downgrade works; upgrade again for the populated checks.
    await conn.run_sync(_run_step, "upgrade")
    await conn.run_sync(_run_step, "downgrade")
    assert (
        await conn.execute(text(f"SELECT to_regclass('{DRAFTS}')"))
    ).scalar_one() is None
    await conn.run_sync(_run_step, "upgrade")

    session = AsyncSession(bind=conn, join_transaction_mode="create_savepoint")
    before = await _counts(session)

    drafts = [
        command(draft_key="kr-buy"),
        command(draft_key="kr-add", kind="add_on", account_mode="toss_live"),
        command(
            draft_key="kr-reduce",
            kind="reduce",
            side="sell",
            reduce_basis="target_reached",
            limit_price="80000",
        ),
        command(
            draft_key="us-cash",
            kind="cash_raise",
            side="sell",
            market="us",
            symbol="AAPL",
            session="us_regular",
            account_mode="toss_live",
            reduce_basis="cash_needed",
            limit_price="190",
        ),
        command(
            draft_key="upbit-buy",
            market="upbit",
            symbol="KRW-BTC",
            session="crypto_24h",
            account_mode="upbit_live",
            limit_price="100000000",
            quantity="0.001",
        ),
    ]
    for draft in drafts:
        await service.save_draft(session, draft, now=NOW)

    # Saving five drafts wrote nothing to any order-side table.
    assert await _counts(session) == before
    stored = int(
        (await session.execute(text(f"SELECT count(*) FROM {DRAFTS}"))).scalar_one()
    )
    assert stored == 5

    # The second save of one key writes version 2 and supersedes version 1.
    second = await service.save_draft(
        session,
        command(
            draft_key="kr-buy",
            quantity="20",
            market="us_day",
            session="us_day",
            symbol="NVDA",
            account_mode="toss_live",
            group_key="new-group",
        ),
        now=NOW,
    )
    assert second.version == 2
    assert second.open is True
    events = (
        await session.execute(
            text(
                f"SELECT version, kind, actor FROM {EVENTS} "
                "WHERE draft_key = 'kr-buy' ORDER BY version"
            )
        )
    ).all()
    assert [(row.version, row.kind) for row in events] == [(1, "superseded")]

    history = await service.get_draft(session, "kr-buy", now=NOW)
    assert history is not None
    assert [version.version for version in history] == [1, 2]
    assert history[0].open is False

    # The latest version must be chosen before any filter, even for open_only=False.
    for filters in (
        {"market": "kr"},
        {"account_mode": "kis_live"},
        {"group_key": "kr-buy"},
    ):
        groups = await service.list_drafts(session, now=NOW, **filters)
        assert all(
            draft.draft_key != "kr-buy" for group in groups for draft in group.drafts
        )
    for filters in (
        {},
        {"market": "us_day", "account_mode": "toss_live", "group_key": "new-group"},
    ):
        groups = await service.list_drafts(session, now=NOW, **filters)
        assert [
            draft.version
            for group in groups
            for draft in group.drafts
            if draft.draft_key == "kr-buy"
        ] == [2]
    assert await _counts(session) == before

    withdrawn = await service.withdraw_draft(
        session, "kr-buy", actor="operator:robin", reason="picked another", now=NOW
    )
    assert withdrawn.open is False
    with pytest.raises(OrderDraftRefused) as exc:
        await service.withdraw_draft(session, "kr-buy", actor="dots", now=NOW)
    assert exc.value.code == "draft_not_open"

    groups = await service.list_drafts(session, open_only=True, now=NOW)
    keys = [draft.draft_key for group in groups for draft in group.drafts]
    assert "kr-buy" not in keys
    assert sorted(keys) == ["kr-add", "kr-reduce", "upbit-buy", "us-cash"]

    for statement in (
        f"UPDATE {DRAFTS} SET note = 'x'",
        f"DELETE FROM {DRAFTS}",
        f"TRUNCATE {DRAFTS}, {EVENTS}",
        f"UPDATE {EVENTS} SET reason = 'x'",
        f"DELETE FROM {EVENTS}",
        f"TRUNCATE {EVENTS}",
    ):
        with pytest.raises(DBAPIError, match="append-only"):
            async with session.begin_nested():
                await session.execute(text(statement))

    with pytest.raises(DBAPIError, match="cannot downgrade with stored order drafts"):
        async with session.begin_nested():
            await (await session.connection()).run_sync(_run_step, "downgrade")

    await session.close()
