"""CI-only PostgreSQL check of the P7 journal's durable constraints."""

import importlib.util
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def _exercise(connection):
    path = Path("alembic/versions/20261214_hk8926_spot_pilot.py")
    spec = importlib.util.spec_from_file_location("p7_migration_db", path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    with Operations.context(MigrationContext.configure(connection)):
        if (
            connection.scalar(
                text("SELECT to_regclass('review.binance_spot_pilot_events')")
            )
            is None
        ):
            migration.upgrade()
        table = "review.binance_spot_pilot_events"
        base = (
            f"INSERT INTO {table} (fingerprint,event_key,kind,request_id,symbol,side,origin,"
            "time_in_force,limit_price,quantity,rationale,details) VALUES "
            "(:fp,:key,'claim',:request_id,'BTCUSDT','BUY','board','GTC',"
            ":price,1,'a valid rationale','{}'::jsonb)"
        )
        params = {
            "fp": "f" * 64,
            "key": "p7-db-test",
            "request_id": "p7-db-test",
            "price": 100,
        }
        connection.execute(text(base), params)
        with pytest.raises(DBAPIError), connection.begin_nested():
            connection.execute(text(base), params)
        dispatch = text(
            f"INSERT INTO {table} (fingerprint,event_key,kind,details) "
            "VALUES (:fp,:key,'dispatch','{}'::jsonb)"
        )
        connection.execute(dispatch, params)
        with pytest.raises(DBAPIError), connection.begin_nested():
            connection.execute(dispatch, params)
        with pytest.raises(DBAPIError), connection.begin_nested():
            connection.execute(
                text(base),
                {
                    **params,
                    "key": "p7-invalid",
                    "request_id": "p7-invalid",
                    "price": 201,
                },
            )
        for statement in (
            f"UPDATE {table} SET event_key=event_key",
            f"DELETE FROM {table}",
            f"TRUNCATE {table}",
        ):
            with pytest.raises(DBAPIError), connection.begin_nested():
                connection.execute(text(statement))
        with pytest.raises(DBAPIError), connection.begin_nested():
            migration.downgrade()


async def test_p7_journal_database_contract(db_session):
    connection = await db_session.connection()
    try:
        await connection.run_sync(_exercise)
    finally:
        await db_session.rollback()
