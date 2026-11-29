"""hk 7095 — daily candle receipt migration.

CI only for the DB part: it uses the pytest-owned throwaway database and runs
the whole round trip inside one transaction that is rolled back. The static
tests at the top need no database.

Covered: existing rows stay NULL, new rows are stamped, downgrade refused while
receipt times or revisions exist, and an empty downgrade/upgrade round trip.
"""

from __future__ import annotations

import importlib.util
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace

import pytest
import pytest_asyncio
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

REPO = Path(__file__).resolve().parents[1]
MIGRATION_PATH = (
    REPO / "alembic" / "versions" / "20261129_hk7095_daily_candle_receipts.py"
)
CANDLES = ("kr_candles_1d", "us_candles_1d", "crypto_candles_1d")


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _captured(step: str) -> list[str]:
    migration = _load(f"hk7095_static_{step}")
    statements: list[str] = []
    migration.op = SimpleNamespace(execute=lambda sql: statements.append(str(sql)))
    getattr(migration, step)()
    return statements


# ---------------------------------------------------------------- static ----


@pytest.mark.unit
def test_the_chain_has_one_head_that_holds_this_revision() -> None:
    migration = _load("hk7095_chain")
    assert migration.down_revision == "20261129_hk7195_alpaca_qty"
    assert len(migration.revision) <= 32
    script = ScriptDirectory.from_config(Config(str(REPO / "alembic.ini")))
    heads = script.get_heads()
    assert len(heads) == 1, heads
    assert migration.revision in {
        r.revision for r in script.walk_revisions("base", heads[0])
    }


@pytest.mark.unit
def test_the_column_is_added_without_a_default_so_old_rows_stay_null() -> None:
    sql = _captured("upgrade")
    for table in CANDLES:
        added = next(
            i
            for i, s in enumerate(sql)
            if table in s and "ADD COLUMN IF NOT EXISTS first_received_at" in s
        )
        assert "DEFAULT" not in sql[added] and "NOT NULL" not in sql[added]
        assert sql[added + 1].endswith(
            f"{table} ALTER COLUMN first_received_at SET DEFAULT now()"
        )
    assert not any(s.lstrip().startswith("UPDATE") for s in sql)


@pytest.mark.unit
def test_every_revision_table_is_guarded_and_granted_to_the_app_role_only() -> None:
    sql = "\n".join(_captured("upgrade"))
    for table in CANDLES:
        revisions = f"{table}_revisions"
        assert f"BEFORE UPDATE OR DELETE ON public.{revisions}" in sql
        assert f"BEFORE TRUNCATE ON public.{revisions}" in sql
        assert f"GRANT SELECT, INSERT ON public.{revisions} TO at_app" in sql
    assert sql.count("rolname = 'at_app'") == 3
    assert "GRANT UPDATE" not in sql and "GRANT ALL" not in sql


@pytest.mark.unit
def test_downgrade_checks_every_table_before_it_drops_anything() -> None:
    sql = _captured("downgrade")
    first_drop = next(
        i for i, s in enumerate(sql) if s.lstrip().startswith(("DROP", "ALTER"))
    )
    checks = "\n".join(sql[:first_drop])
    for table in CANDLES:
        assert f"SELECT 1 FROM public.{table}_revisions" in checks
        assert f"SELECT 1 FROM public.{table} WHERE first_received_at" in checks
    assert checks.count("RAISE EXCEPTION") == 6


# -------------------------------------------------------------------- DB ----


def _run_step(sync_conn, step: str) -> None:
    migration = _load(f"hk7095_db_{step}")
    with Operations.context(MigrationContext.configure(sync_conn)):
        getattr(migration, step)()


@pytest_asyncio.fixture
async def conn(db_session) -> AsyncIterator:
    """One transaction, rolled back, on the pre-hk-7095 shape of the tables."""
    from app.core.db import engine
    from tests._run_owned_database import validate_run_owned_database_url

    validate_run_owned_database_url(engine.url)
    await db_session.rollback()
    async with engine.connect() as connection:
        transaction = await connection.begin()
        try:
            for table in CANDLES:
                await connection.execute(
                    text(f"DROP TABLE IF EXISTS public.{table}_revisions")
                )
                await connection.execute(text(f"DELETE FROM public.{table}"))
                await connection.execute(
                    text(
                        f"ALTER TABLE public.{table} "
                        "DROP COLUMN IF EXISTS first_received_at"
                    )
                )
            yield connection
        finally:
            await transaction.rollback()


async def _bar(connection, symbol: str) -> None:
    await connection.execute(
        text(
            "INSERT INTO public.kr_candles_1d (time, symbol, venue, open, high, "
            "low, close, volume, value, source) VALUES "
            "('2026-11-20T00:00:00Z', :symbol, 'KRX', 1, 1, 1, 1, 1, 1, 'kis')"
        ),
        {"symbol": symbol},
    )


async def _receipts(connection) -> dict[str, bool]:
    result = await connection.execute(
        text(
            "SELECT symbol, first_received_at IS NOT NULL AS stamped "
            "FROM public.kr_candles_1d"
        )
    )
    return {row.symbol: row.stamped for row in result}


def _us_revision(batch_id: str, kind: str = "change") -> str:
    return (
        "INSERT INTO public.us_candles_1d_revisions (time, symbol, exchange, "
        "prev_open, prev_high, prev_low, prev_close, prev_volume, prev_value, "
        "prev_source, prev_ingested_at, new_open, new_high, new_low, new_close, "
        "new_volume, new_value, new_source, observed_at, batch_id, kind) VALUES "
        "(now(), 'X', 'NASD', 1,1,1,1,1,1,'kis', now(), 1,1,1,2,1,1,'kis', "
        f"now(), '{batch_id}', '{kind}')"
    )


async def _refused(connection, step_or_sql: str, match: str) -> None:
    savepoint = await connection.begin_nested()
    with pytest.raises(DBAPIError, match=match):
        if step_or_sql == "downgrade":
            await connection.run_sync(_run_step, "downgrade")
        else:
            await connection.execute(text(step_or_sql))
    await savepoint.rollback()


@pytest.mark.integration
@pytest.mark.asyncio
async def test_upgrade_leaves_old_rows_null_and_downgrade_refuses_evidence(
    conn,
) -> None:
    await _bar(conn, "OLD")
    await conn.run_sync(_run_step, "upgrade")
    await _bar(conn, "NEW")
    assert await _receipts(conn) == {"OLD": False, "NEW": True}
    # a second upgrade changes nothing
    await conn.run_sync(_run_step, "upgrade")
    assert await _receipts(conn) == {"OLD": False, "NEW": True}

    await _refused(conn, "downgrade", "contains first receipt times")
    assert await _receipts(conn) == {"OLD": False, "NEW": True}

    # with only unstamped rows there is nothing to lose
    await conn.execute(text("DELETE FROM public.kr_candles_1d WHERE symbol = 'NEW'"))
    await conn.run_sync(_run_step, "downgrade")
    gone = await conn.scalar(
        text("SELECT to_regclass('public.kr_candles_1d_revisions') IS NULL")
    )
    assert gone is True
    await conn.run_sync(_run_step, "upgrade")
    assert await _receipts(conn) == {"OLD": False}

    await conn.execute(text(_us_revision("migration-test")))
    await _refused(conn, "downgrade", "us_candles_1d_revisions contains revisions")
    for statement in (
        "UPDATE public.us_candles_1d_revisions SET batch_id = 'y'",
        "DELETE FROM public.us_candles_1d_revisions",
        "TRUNCATE public.us_candles_1d_revisions",
    ):
        await _refused(conn, statement, "append-only")
    await _refused(conn, _us_revision("  "), "batch_id_check")
    await _refused(conn, _us_revision("x", "other"), "kind_check")
    # the sample row changes the close, so it cannot pose as a confirmation
    await _refused(
        conn,
        _us_revision("x", "confirmation"),
        "ck_us_candles_1d_revisions_confirmation",
    )
    count = await conn.scalar(
        text("SELECT count(*) FROM public.us_candles_1d_revisions")
    )
    assert count == 1
