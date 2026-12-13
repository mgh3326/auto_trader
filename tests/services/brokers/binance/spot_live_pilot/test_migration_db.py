"""CI-only PostgreSQL check of the P7 journal's durable constraints."""

import asyncio
import importlib.util
import uuid
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.pool import NullPool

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


async def test_p7_kill_and_global_advisory_fences_serialize(db_session):
    """CI only: separate sessions cannot pass either short fence together."""
    from app.core.db import engine

    async with engine.connect() as first, engine.connect() as second:
        try:
            for lock, attempt in (
                (
                    "SELECT pg_advisory_xact_lock(7441001)",
                    "SELECT pg_try_advisory_xact_lock(7441001)",
                ),
                (
                    "SELECT pg_advisory_xact_lock(hashtextextended('binance-spot-p7-kill', 0))",
                    "SELECT pg_try_advisory_xact_lock(hashtextextended('binance-spot-p7-kill', 0))",
                ),
            ):
                await first.execute(text(lock))
                assert await second.scalar(text(attempt)) is False
                await first.rollback()
                assert await second.scalar(text(attempt)) is True
                await second.rollback()
        finally:
            await first.rollback()
            await second.rollback()


@pytest.mark.parametrize("kind", ["kill", "kill_pending"])
async def test_p7_kill_insert_does_not_wait_for_shared_loss_lock(db_session, kind):
    """CI only: another pilot's shared lock cannot prevent the local latch."""
    from app.core.db import engine

    connection = await db_session.connection()

    def ensure_table(sync_connection):
        if sync_connection.scalar(
            text("SELECT to_regclass('review.binance_spot_pilot_events')")
        ):
            return
        path = Path("alembic/versions/20261214_hk8926_spot_pilot.py")
        spec = importlib.util.spec_from_file_location("p7_kill_migration_db", path)
        assert spec is not None and spec.loader is not None
        migration = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(migration)
        with Operations.context(MigrationContext.configure(sync_connection)):
            migration.upgrade()

    try:
        await connection.run_sync(ensure_table)
        async with engine.connect() as holder:
            try:
                await holder.execute(text("SELECT pg_advisory_xact_lock(7441001)"))
                await asyncio.wait_for(
                    connection.execute(
                        text(
                            "INSERT INTO review.binance_spot_pilot_events "
                            "(fingerprint,event_key,kind,details) "
                            "VALUES (:fp,:key,:kind,'{}'::jsonb)"
                        ),
                        {
                            "fp": "a" * 64,
                            "key": "p7k-" + uuid.uuid4().hex[:24],
                            "kind": kind,
                        },
                    ),
                    timeout=2,
                )
                await connection.execute(text("SET LOCAL lock_timeout = '250ms'"))
                with pytest.raises(DBAPIError) as blocked:
                    async with connection.begin_nested():
                        await connection.execute(
                            text(
                                "INSERT INTO review.binance_spot_pilot_events "
                                "(fingerprint,event_key,kind,details) "
                                "VALUES (:fp,:key,'dispatch','{}'::jsonb)"
                            ),
                            {
                                "fp": "a" * 64,
                                "key": "p7-" + uuid.uuid4().hex[:24],
                            },
                        )
                assert blocked.value.orig.sqlstate == "55P03"
            finally:
                await holder.rollback()
    finally:
        await db_session.rollback()


async def test_p7_journal_overrides_repeatable_read_database_default(
    db_session, monkeypatch
):
    """CI only: fences require a fresh READ COMMITTED snapshot after waiting."""
    from app.core.db import engine
    from app.services.brokers.binance.spot_live_pilot import journal

    original_factory = journal.create_async_engine
    server_options = {
        "server_settings": {"default_transaction_isolation": "repeatable read"}
    }
    baseline = original_factory(
        engine.url, poolclass=NullPool, connect_args=server_options
    )
    try:
        async with baseline.connect() as connection:
            assert await connection.scalar(text("SHOW transaction_isolation")) == (
                "repeatable read"
            )
    finally:
        await baseline.dispose()

    def repeatable_read_default(url, **kwargs):
        return original_factory(url, connect_args=server_options, **kwargs)

    monkeypatch.setattr(journal, "create_async_engine", repeatable_read_default)
    async with journal.open_journal(engine.url, "a" * 64, lease=False) as store:
        assert await store.connection.scalar(text("SHOW transaction_isolation")) == (
            "read committed"
        )


@pytest.mark.parametrize("winner", ["kill", "dispatch"])
async def test_p7_kill_and_dispatch_transaction_order(db_session, monkeypatch, winner):
    """CI only: exercise Journal's two actual lock-order interleavings."""
    from decimal import Decimal

    from app.core.db import engine
    from app.services.brokers.binance.spot_live_pilot import journal

    schema = "p7_test_" + uuid.uuid4().hex[:16]
    table = f"{schema}.events"
    tasks = []
    release = asyncio.Event()
    created = False
    try:
        async with engine.begin() as setup:
            await setup.execute(text(f"CREATE SCHEMA {schema}"))
            await setup.execute(
                text(
                    f"CREATE TABLE {table} (id bigserial PRIMARY KEY, "
                    "fingerprint text NOT NULL, event_key text NOT NULL, kind text NOT NULL, "
                    "request_id text, symbol text, side text, origin text, time_in_force text, "
                    "limit_price numeric, quantity numeric, rationale text, line_ref text, "
                    "line_price numeric, details jsonb NOT NULL)"
                )
            )
        created = True
        monkeypatch.setattr(journal, "TABLE", table)
        async with (
            engine.connect() as kill_conn,
            engine.connect() as writer_conn,
            engine.connect() as observer,
        ):
            await kill_conn.execution_options(isolation_level="READ COMMITTED")
            await writer_conn.execution_options(isolation_level="READ COMMITTED")
            await observer.execution_options(isolation_level="READ COMMITTED")
            kill_pid = await kill_conn.scalar(text("SELECT pg_backend_pid()"))
            writer_pid = await writer_conn.scalar(text("SELECT pg_backend_pid()"))
            await kill_conn.commit()
            await writer_conn.commit()
            killer = journal.Journal(kill_conn, "a" * 64, kill_pid)
            writer = journal.Journal(writer_conn, "a" * 64, writer_pid)
            claim = journal.OrderClaim(
                "race-test",
                "BTCUSDT",
                "SELL",
                "board",
                "GTC",
                Decimal("100"),
                Decimal("1"),
                "written rationale",
                None,
                {},
            )
            entered = asyncio.Event()
            subject = killer if winner == "kill" else writer
            original_insert = subject._insert

            async def paused_insert(statement, params):
                entered.set()
                await release.wait()
                return await original_insert(statement, params)

            assert await writer.claim_order(claim)
            monkeypatch.setattr(subject, "_insert", paused_insert)

            async def dispatch():
                async with writer.entry_fence(buy=False):
                    return await writer.dispatch(claim.key)

            try:
                if winner == "kill":
                    leading = asyncio.create_task(killer.kill("kill-test", "stop"))
                    blocked_pid, blocker_pid = writer_pid, kill_pid
                else:
                    leading = asyncio.create_task(dispatch())
                    blocked_pid, blocker_pid = kill_pid, writer_pid
                tasks.append(leading)
                await asyncio.wait_for(entered.wait(), timeout=2)
                following = asyncio.create_task(
                    dispatch() if winner == "kill" else killer.kill("kill-test", "stop")
                )
                tasks.append(following)
                for _ in range(100):
                    blocked = await observer.scalar(
                        text("SELECT :blocker = ANY(pg_blocking_pids(:blocked))"),
                        {"blocker": blocker_pid, "blocked": blocked_pid},
                    )
                    if blocked:
                        break
                    await asyncio.sleep(0.02)
                assert blocked, "the second transaction did not wait for the P7 fence"
                release.set()
                if winner == "kill":
                    assert await asyncio.wait_for(leading, timeout=2) == "kill"
                    with pytest.raises(journal.FenceRefused, match="pilot_killed"):
                        await asyncio.wait_for(following, timeout=2)
                    assert (
                        await observer.scalar(
                            text(f"SELECT count(*) FROM {table} WHERE kind='dispatch'")
                        )
                        == 0
                    )
                else:
                    assert await asyncio.wait_for(leading, timeout=2) is True
                    assert (
                        await asyncio.wait_for(following, timeout=2) == "kill_pending"
                    )
            finally:
                release.set()
                for task in tasks:
                    if not task.done():
                        task.cancel()
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        if created:
            async with engine.begin() as cleanup:
                await cleanup.execute(text(f"DROP SCHEMA {schema} CASCADE"))
