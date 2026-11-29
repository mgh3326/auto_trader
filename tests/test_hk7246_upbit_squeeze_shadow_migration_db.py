"""hk 7246 migration/writer round trip. Database execution is CI-only."""

from __future__ import annotations

import importlib.util
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.upbit_squeeze_shadow import writer

ROOT = Path(__file__).resolve().parents[1]
MIGRATION_PATH = ROOT / "alembic/versions/20261129_hk7246_upbit_squeeze_shadow.py"
BARS = "research.upbit_squeeze_shadow_bars"
OUTCOMES = "research.upbit_squeeze_shadow_outcomes"
SOURCE_CHECKS = "research.upbit_squeeze_shadow_source_checks"
OPEN = datetime(2026, 11, 29, 0, 0, tzinfo=UTC)


def _load():
    spec = importlib.util.spec_from_file_location("hk7246_migration", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _run_step(sync_conn, step: str) -> None:
    migration = _load()
    with Operations.context(MigrationContext.configure(sync_conn)):
        getattr(migration, step)()


@pytest_asyncio.fixture
async def conn():
    from app.core.db import engine
    from tests._run_owned_database import validate_run_owned_database_url

    validate_run_owned_database_url(engine.url)
    async with engine.connect() as connection:
        try:
            await connection.execute(text("CREATE SCHEMA IF NOT EXISTS research"))
            await connection.execute(text(f"DROP TABLE IF EXISTS {OUTCOMES} CASCADE"))
            await connection.execute(
                text(f"DROP TABLE IF EXISTS {SOURCE_CHECKS} CASCADE")
            )
            await connection.execute(
                text(
                    "DROP TABLE IF EXISTS public.upbit_candle_collection_receipts CASCADE"
                )
            )
            await connection.execute(text(f"DROP TABLE IF EXISTS {BARS} CASCADE"))
            yield connection
        finally:
            await connection.rollback()


async def _rejected(session: AsyncSession, action) -> bool:
    try:
        async with session.begin_nested():
            await action()
    except (IntegrityError, DBAPIError):
        return True
    return False


def _bar(open_at: datetime, state: str, *, release: bool = False) -> dict[str, object]:
    return {
        "market": "KRW-BTC",
        "exploratory": False,
        "bar_open_at": open_at,
        "bar_close_at": open_at + timedelta(minutes=15),
        "first_received_at": open_at + timedelta(minutes=16),
        "state": state,
        "unknown_reason": None,
        "bb_lower": Decimal("99.5"),
        "bb_upper": Decimal("100.5"),
        "kc_lower": Decimal("99"),
        "kc_upper": Decimal("101"),
        "is_release": release,
        "prior_realized_variance": Decimal("0.0001"),
        "sample_eligible": True,
    }


@pytest.mark.asyncio
@pytest.mark.integration
async def test_upgrade_writer_append_only_and_downgrade_refusal(conn) -> None:
    await conn.run_sync(_run_step, "upgrade")
    session = AsyncSession(bind=conn, join_transaction_mode="create_savepoint")
    first = _bar(OPEN, "OFF", release=True)
    columns = ", ".join(first)
    values = ", ".join(f":{key}" for key in first)
    await session.execute(
        text(f"INSERT INTO {BARS} ({columns}) VALUES ({values})"), first
    )
    outcome_sql = text(f"""
        INSERT INTO {OUTCOMES} (market, bar_open_at, computed_at, realized_variance)
        VALUES ('KRW-BTC', :opened, :computed, :variance)
    """)
    params = {
        "opened": OPEN,
        "computed": OPEN + timedelta(hours=2),
        "variance": Decimal("0.001234567890123456789"),
    }
    assert await _rejected(
        session, lambda: session.execute(outcome_sql, params | {"variance": None})
    )
    await session.execute(outcome_sql, params)
    assert (
        await session.execute(text(f"SELECT realized_variance FROM {OUTCOMES}"))
    ).scalar_one() == params["variance"]

    await writer.insert_source_check(
        session,
        market="KRW-BTC",
        minute_at=OPEN,
        checked_at=OPEN + timedelta(hours=1),
        source_minute_present=False,
        stored_minute_present=False,
        reason="source_no_trade",
    )
    assert await _rejected(
        session,
        lambda: writer.insert_source_check(
            session,
            market="KRW-BTC",
            minute_at=OPEN + timedelta(minutes=1),
            checked_at=OPEN + timedelta(hours=1),
            source_minute_present=False,
            stored_minute_present=False,
            reason=None,
        ),
    )
    assert await _rejected(
        session,
        lambda: session.execute(
            text(f"DELETE FROM {SOURCE_CHECKS} WHERE minute_at=:opened"),
            {"opened": OPEN},
        ),
    )

    assert await _rejected(
        session,
        lambda: session.execute(
            text(f"UPDATE {BARS} SET state='ON' WHERE bar_open_at=:opened"),
            {"opened": OPEN},
        ),
    )
    assert await _rejected(
        session,
        lambda: session.execute(
            text(f"DELETE FROM {BARS} WHERE bar_open_at=:opened"), {"opened": OPEN}
        ),
    )
    assert await _rejected(
        session, lambda: session.execute(text(f"TRUNCATE {OUTCOMES}"))
    )
    assert await _rejected(
        session,
        lambda: conn.run_sync(_run_step, "downgrade"),
    )


@pytest.mark.asyncio
@pytest.mark.integration
async def test_empty_upgrade_downgrade_round_trip(conn) -> None:
    await conn.run_sync(_run_step, "upgrade")
    await conn.run_sync(_run_step, "downgrade")
    tables = (
        await conn.execute(
            text("SELECT to_regclass(:bars), to_regclass(:outcomes)"),
            {"bars": BARS, "outcomes": OUTCOMES},
        )
    ).one()
    assert tuple(tables) == (None, None)
