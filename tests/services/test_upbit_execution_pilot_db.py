"""CI-only checks for the actual Upbit P1 PostgreSQL migration."""

import importlib.util
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
TABLE = "public.upbit_execution_pilot_events"
MIGRATION = (
    Path(__file__).resolve().parents[2]
    / "alembic/versions/20261129_hk7372_upbit_pilot.py"
)


def _migrate(connection, *, downgrade=False):
    spec = importlib.util.spec_from_file_location(MIGRATION.stem, MIGRATION)
    assert spec and spec.loader
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    with Operations.context(MigrationContext.configure(connection)):
        if downgrade:
            migration.downgrade()
        else:
            migration.upgrade()


async def test_pilot_journal_enforces_insert_only_and_unique_claims(db_session):
    async with db_session.begin():
        connection = await db_session.connection()
        await connection.run_sync(_migrate)
        insert = text(
            f"INSERT INTO {TABLE} (occurred_at, event) VALUES (now(), CAST(:event AS jsonb))"
        )
        claim = {
            "event": '{"kind":"claim","at":"2026-12-01T12:00:00+09:00",'
            '"key":"synthetic-child","account_ref":"synthetic-account"}'
        }
        await db_session.execute(insert, claim)
        with pytest.raises(IntegrityError, match="uq_upbit_pilot_leg_event"):
            async with db_session.begin_nested():
                await db_session.execute(insert, claim)

        for statement in (
            f"UPDATE {TABLE} SET occurred_at = now()",
            f"DELETE FROM {TABLE}",
            f"TRUNCATE {TABLE}",
        ):
            with pytest.raises(DBAPIError, match="pilot journal is insert-only"):
                async with db_session.begin_nested():
                    await db_session.execute(text(statement))
        with pytest.raises(
            DBAPIError, match="refusing to drop recorded Upbit pilot evidence"
        ):
            async with connection.begin_nested():
                await connection.run_sync(_migrate, downgrade=True)
        assert await db_session.scalar(text(f"SELECT count(*) FROM {TABLE}")) == 1
        await db_session.rollback()


async def test_empty_pilot_journal_can_be_downgraded(db_session):
    async with db_session.begin():
        connection = await db_session.connection()
        await connection.run_sync(_migrate)
        await connection.run_sync(_migrate, downgrade=True)
        assert await db_session.scalar(text(f"SELECT to_regclass('{TABLE}')")) is None
        await db_session.rollback()
