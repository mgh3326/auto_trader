"""hk 7901 — research.kr_rsi_5m migration and its append-only store.

Static checks need no database. The DB part is CI only: it runs the migration
upgrade/downgrade inside one rolled-back transaction on the pytest-owned
database, then exercises the recorder's writer against the migrated table.
"""

from __future__ import annotations

import dataclasses
import importlib.util
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import pytest_asyncio
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.research_candles.rsi_5m import (
    POLICY_VERSION,
    RsiObservation,
    append_observations,
)
from scripts.export_market_data_schema import offline_sql

REPO = Path(__file__).resolve().parents[1]
MIGRATION_PATH = REPO / "alembic" / "versions" / "20261202_hk7901_kr_rsi_5m.py"
REVISION = "20261202_hk7901_kr_rsi_5m"
PARENT_REVISION = "20261201_hk7857_toss_ai"
TABLE = "research.kr_rsi_5m"
FUNCTION = "research.kr_rsi_5m_reject_mutation"
BUCKET = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _downgrade_sql() -> str:
    migration = _load("hk7901_downgrade_sql")
    migration.upgrade = migration.downgrade
    return offline_sql(migration)


# ----------------------------------------------------------------- static ---


@pytest.mark.unit
def test_revision_chain_and_single_head() -> None:
    migration = _load("hk7901_chain")
    assert migration.revision == REVISION
    assert migration.down_revision == PARENT_REVISION
    # alembic_version.version_num is VARCHAR(32) on production databases.
    assert len(REVISION) <= 32
    directory = ScriptDirectory.from_config(Config(str(REPO / "alembic.ini")))
    heads = directory.get_heads()
    assert len(heads) == 1, heads
    ancestry = {rev.revision for rev in directory.walk_revisions("base", heads[0])}
    assert {REVISION, PARENT_REVISION} <= ancestry


@pytest.mark.unit
def test_upgrade_creates_the_draft_table_shape() -> None:
    upgrade = offline_sql(_load("hk7901_upgrade_sql"))
    assert "CREATE SCHEMA IF NOT EXISTS research" in upgrade
    assert "CREATE TABLE research.kr_rsi_5m" in upgrade
    for column in (
        "symbol TEXT NOT NULL",
        "venue TEXT NOT NULL",
        "bucket_start TIMESTAMP WITH TIME ZONE NOT NULL",
        "policy_version TEXT NOT NULL",
        "rsi DOUBLE PRECISION",
        "reason TEXT",
        "first_received_at TIMESTAMP WITH TIME ZONE NOT NULL",
        "late BOOLEAN NOT NULL",
        "stored_at TIMESTAMP WITH TIME ZONE DEFAULT clock_timestamp() NOT NULL",
    ):
        assert column in upgrade, column
    assert (
        "pk_research_kr_rsi_5m PRIMARY KEY (symbol, venue, bucket_start, policy_version)"
        in upgrade
    )
    for check in (
        "ck_research_kr_rsi_5m_venue CHECK (venue IN ('KRX', 'NTX'))",
        "ck_research_kr_rsi_5m_rsi CHECK (rsi BETWEEN 0 AND 100)",
        "ck_research_kr_rsi_5m_reason CHECK (reason IN ('insufficient_bars', 'undefined_rsi'))",
        "ck_research_kr_rsi_5m_rsi_reason CHECK ((rsi IS NULL) = (reason IS NOT NULL))",
    ):
        assert check in upgrade, check
    assert f"CREATE FUNCTION {FUNCTION}()" in upgrade
    assert "restrict_violation" in upgrade
    assert "CREATE TRIGGER reject_mutation" in upgrade
    assert "BEFORE UPDATE OR DELETE OR TRUNCATE" in upgrade
    assert f"ON {TABLE} FOR EACH STATEMENT" in upgrade


@pytest.mark.unit
def test_conditional_grants_match_the_draft() -> None:
    upgrade = offline_sql(_load("hk7901_grants_sql"))
    assert "rolname = 'at_app'" in upgrade
    assert "rolname = 'at_factortrail_reader'" in upgrade
    assert "GRANT USAGE ON SCHEMA research TO at_app" in upgrade
    assert f"GRANT SELECT, INSERT ON {TABLE} TO at_app" in upgrade
    assert "GRANT USAGE ON SCHEMA research TO at_factortrail_reader" in upgrade
    assert f"GRANT SELECT ON {TABLE} TO at_factortrail_reader" in upgrade
    grants = [
        line.strip()
        for line in upgrade.splitlines()
        if line.strip().startswith("GRANT ")
    ]
    assert grants == [
        "GRANT USAGE ON SCHEMA research TO at_app;",
        f"GRANT SELECT, INSERT ON {TABLE} TO at_app;",
        "GRANT USAGE ON SCHEMA research TO at_factortrail_reader;",
        f"GRANT SELECT ON {TABLE} TO at_factortrail_reader;",
    ]
    assert not any("UPDATE" in g or "DELETE" in g or "ALL" in g for g in grants)


@pytest.mark.unit
def test_downgrade_locks_refuses_rows_then_drops() -> None:
    downgrade = _downgrade_sql()
    lock_at = downgrade.index(f"LOCK TABLE {TABLE} IN ACCESS EXCLUSIVE MODE")
    refuse_at = downgrade.index("cannot downgrade nonempty research.kr_rsi_5m")
    drop_at = downgrade.index("DROP TABLE research.kr_rsi_5m")
    fn_at = downgrade.index(f"DROP FUNCTION {FUNCTION}()")
    assert lock_at < refuse_at < drop_at < fn_at
    assert "restrict_violation" in downgrade


# -------------------------------------------------------------------- DB ----


def _run_step(sync_conn, step: str) -> None:
    migration = _load(f"hk7901_db_{step}")
    context = MigrationContext.configure(sync_conn)
    with Operations.context(context):
        getattr(migration, step)()


@pytest_asyncio.fixture
async def conn():
    from app.core.db import engine
    from tests._run_owned_database import validate_run_owned_database_url

    validate_run_owned_database_url(engine.url)
    async with engine.connect() as connection:
        try:
            await connection.execute(text("CREATE SCHEMA IF NOT EXISTS research"))
            await connection.execute(text(f"DROP TABLE IF EXISTS {TABLE} CASCADE"))
            await connection.execute(text(f"DROP FUNCTION IF EXISTS {FUNCTION}()"))
            yield connection
        finally:
            await connection.rollback()


def _observation(**overrides) -> RsiObservation:
    base = RsiObservation(
        symbol="005930",
        venue="KRX",
        bucket_start=BUCKET,
        rsi=62.5,
        reason=None,
        first_received_at=BUCKET + timedelta(minutes=6),
        late=False,
    )
    return dataclasses.replace(base, **overrides)


async def _insert_raw(
    session: AsyncSession,
    *,
    symbol: str = "000660",
    venue: str = "KRX",
    rsi: float | None = 50.0,
    reason: str | None = None,
) -> None:
    await session.execute(
        text(
            f"INSERT INTO {TABLE} (symbol, venue, bucket_start, policy_version, "
            "rsi, reason, first_received_at, late) VALUES (:symbol, :venue, "
            ":bucket, :policy, :rsi, :reason, :received, false)"
        ),
        {
            "symbol": symbol,
            "venue": venue,
            "bucket": BUCKET,
            "policy": POLICY_VERSION,
            "rsi": rsi,
            "reason": reason,
            "received": BUCKET,
        },
    )


@pytest.mark.asyncio
@pytest.mark.integration
async def test_round_trip_writer_checks_trigger_and_downgrade_refusal(conn) -> None:
    # An empty downgrade works; upgrade again for the populated checks.
    await conn.run_sync(_run_step, "upgrade")
    await conn.run_sync(_run_step, "downgrade")
    assert (
        await conn.execute(text(f"SELECT to_regclass('{TABLE}')"))
    ).scalar_one() is None
    await conn.run_sync(_run_step, "upgrade")

    session = AsyncSession(bind=conn, join_transaction_mode="create_savepoint")

    first = _observation()
    second = _observation(
        venue="NTX",
        rsi=None,
        reason="insufficient_bars",
        bucket_start=BUCKET + timedelta(minutes=5),
    )
    assert await append_observations(session, [first, second]) == 2
    # ON CONFLICT DO NOTHING keeps the first stored observation.
    later = _observation(rsi=1.0, first_received_at=BUCKET + timedelta(hours=1))
    assert await append_observations(session, [later]) == 0
    kept = (
        await session.execute(
            text(
                f"SELECT rsi, stored_at FROM {TABLE} "
                "WHERE symbol = '005930' AND venue = 'KRX'"
            )
        )
    ).one()
    assert kept.rsi == pytest.approx(62.5)
    assert kept.stored_at is not None

    for kwargs in (
        {"venue": "XXX"},
        {"rsi": 101.0},
        {"rsi": -1.0},
        {"rsi": None, "reason": "other"},
        {"rsi": None, "reason": None},
        {"rsi": 50.0, "reason": "undefined_rsi"},
    ):
        with pytest.raises(IntegrityError):
            async with session.begin_nested():
                await _insert_raw(session, **kwargs)

    for statement in (
        f"UPDATE {TABLE} SET late = true",
        f"DELETE FROM {TABLE}",
        f"TRUNCATE {TABLE}",
    ):
        with pytest.raises(DBAPIError, match="append-only"):
            async with session.begin_nested():
                await session.execute(text(statement))

    with pytest.raises(DBAPIError, match="rows exist"):
        async with session.begin_nested():
            await (await session.connection()).run_sync(_run_step, "downgrade")

    await session.close()
