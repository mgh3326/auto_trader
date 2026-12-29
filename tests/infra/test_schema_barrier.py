"""ROB-723 regression tests for the xdist-shared test-schema barrier.

Covers four concerns:

1. The deadlock-retry buffer (``tests._db_retry.run_with_deadlock_retry``)
   must transparently absorb transient ``SQLSTATE 40P01`` deadlock errors
   without retrying non-deadlock failures.
2. The unified DDL in ``tests._schema_bootstrap.apply_test_schema`` must be
   idempotent and must preserve the columns/constraints guaranteed by the
   pre-ROB-723 fixtures (incl. the ROB-455 decision CHECK unique to the
   investment-reports helper).
3. The session-scoped barrier fixture in ``tests.conftest`` must leave a
   durable sentinel in each run-owned database.
4. The ``db_session`` and helper ``session`` fixtures must no longer carry
   DDL inline (schema parity is owned by the barrier).

A concurrency stress test keeps the explicit shared-DB opt-in cleanup path
covered even though normal serial and xdist runs no longer share a database.
"""

from __future__ import annotations

import asyncio
import inspect
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import uuid4

import asyncpg
import pytest
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.core.config import settings
from tests._db_retry import run_with_deadlock_retry
from tests._run_owned_database import (
    TEST_DATABASE_URL_ENV,
    is_test_database_url_named,
    validate_run_owned_database_url,
)


def _require_named_test_database() -> None:
    """Skip a direct-DB test while no PostgreSQL server was named.

    These tests are not DB items by marker or fixture name, so collection does
    not skip them. Without this check they would connect to the refusing
    default address and fail instead of skipping with a reason. Under CI
    (``CI=true``) the same selection fails and names the variable, as the
    database bootstrap does, so CI never reports a silent skip.
    """

    if is_test_database_url_named():
        return
    if os.environ.get("CI") == "true":
        raise RuntimeError(
            f"{TEST_DATABASE_URL_ENV} is unset or blank, so this direct-DB test "
            "has no named test server; CI must set it (see tests/TEST_DATABASES.md)"
        )
    pytest.skip(
        f"{TEST_DATABASE_URL_ENV} is unset: this direct-DB test needs a "
        "named test server (see tests/TEST_DATABASES.md)"
    )


@asynccontextmanager
async def _throwaway_schema_db() -> AsyncIterator[AsyncEngine]:
    """Yield an engine on a dedicated one-off database (ROB-968).

    The DDL-idempotency and cleanup-hammer tests below must NOT run against
    the shared xdist test DB: apply_test_schema takes AccessExclusiveLock per
    DDL statement and the cleanup hammer both lock and empty related tables —
    deadlocking (and deleting rows under)
    sibling workers whenever shard composition co-schedules review-DML files
    (runs 29643108579 / 29643559556 / 29643876785). A throwaway database
    preserves exactly what these tests assert while making the module inert
    for every other worker. Pattern from paper_cohort/test_migration.py.
    """
    _require_named_test_database()
    base_url = validate_run_owned_database_url(settings.DATABASE_URL)
    if base_url.get_backend_name() != "postgresql":
        pytest.skip("schema-barrier DDL tests require PostgreSQL")
    database = f"rob968_barrier_{uuid4().hex}"
    admin = await asyncpg.connect(
        user=base_url.username,
        password=base_url.password,
        host=base_url.host,
        port=base_url.port,
        database="postgres",
    )
    try:
        await admin.execute(f'CREATE DATABASE "{database}"')
        engine = create_async_engine(
            base_url.set(database=database).render_as_string(hide_password=False),
            # The Task-6 hammer holds a guard connection per task while its
            # body opens a second one (16 tasks) — outgrow the default pool.
            pool_size=25,
            max_overflow=25,
        )
        try:
            yield engine
        finally:
            await engine.dispose()
            await admin.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = $1 AND pid <> pg_backend_pid()",
                database,
            )
            await admin.execute(f'DROP DATABASE "{database}"')
    finally:
        await admin.close()


# --------------------------------------------------------------------------- #
# Task 1: deadlock-retry buffer.                                              #
# --------------------------------------------------------------------------- #
class _FakeDeadlock(DBAPIError):
    def __init__(self) -> None:
        super().__init__("stmt", {}, Exception("deadlock detected"))


class _FakeOtherDBAPIError(DBAPIError):
    def __init__(self) -> None:
        super().__init__("stmt", {}, Exception("unique constraint violated"))


@pytest.mark.asyncio
async def test_retry_succeeds_after_transient_deadlock():
    calls = {"n": 0}
    rolled_back = {"n": 0}

    async def op():
        calls["n"] += 1
        if calls["n"] < 3:
            raise _FakeDeadlock()
        return "ok"

    async def rollback():
        rolled_back["n"] += 1

    result = await run_with_deadlock_retry(op, rollback=rollback, base_delay=0.0)
    assert result == "ok"
    assert calls["n"] == 3
    assert rolled_back["n"] == 2  # rolled back before each retry


@pytest.mark.asyncio
async def test_retry_reraises_non_deadlock_immediately():
    calls = {"n": 0}

    async def op():
        calls["n"] += 1
        raise _FakeOtherDBAPIError()

    with pytest.raises(DBAPIError):
        await run_with_deadlock_retry(op, base_delay=0.0)
    assert calls["n"] == 1  # no retry on non-deadlock


@pytest.mark.asyncio
async def test_retry_gives_up_after_attempts():
    async def op():
        raise _FakeDeadlock()

    with pytest.raises(DBAPIError):
        await run_with_deadlock_retry(op, attempts=3, base_delay=0.0)


# --------------------------------------------------------------------------- #
# Task 2: apply_test_schema() must be idempotent + preserve drift columns.    #
# --------------------------------------------------------------------------- #
from tests._schema_bootstrap import (  # noqa: E402
    _DDL_STATEMENTS,
    apply_test_schema,
    schema_content_hash,
)


def test_order_proposal_action_columns_have_persistent_schema_alters():
    ddl = "\n".join(_DDL_STATEMENTS)
    assert "order_proposals ADD COLUMN IF NOT EXISTS action" in ddl
    assert "order_proposals ADD COLUMN IF NOT EXISTS target_broker_order_id" in ddl


@pytest.mark.asyncio
async def test_apply_test_schema_is_idempotent():
    """Applying the unified DDL twice must not raise, and key drift columns
    guaranteed by the old fixtures must exist afterward."""
    from sqlalchemy import text

    async with _throwaway_schema_db() as engine:
        async with engine.begin() as conn:
            await apply_test_schema(conn)
        async with engine.begin() as conn:
            await apply_test_schema(conn)  # second run: no-op, must not error

        await _assert_drift_columns(engine, text)


async def _assert_drift_columns(engine, text):
    async with engine.connect() as conn:
        got = (
            await conn.execute(
                text(
                    "SELECT 1 FROM information_schema.columns "
                    "WHERE table_schema='review' "
                    "AND table_name='investment_reports' "
                    "AND column_name='snapshot_bundle_uuid'"
                )
            )
        ).first()
        assert got is not None
        got2 = (
            await conn.execute(
                text(
                    "SELECT 1 FROM pg_constraint "
                    "WHERE conname='ck_investment_report_item_decisions_decision'"
                )
            )
        ).first()
        assert got2 is not None


def test_schema_content_hash_is_stable_and_hex():
    h1 = schema_content_hash()
    h2 = schema_content_hash()
    assert h1 == h2
    assert len(h1) == 64 and all(c in "0123456789abcdef" for c in h1)


# --------------------------------------------------------------------------- #
# Task 3: the bootstrap barrier must record the current schema hash.          #
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_bootstrap_sentinel_present_after_session(_bootstrap_test_schema):
    """The barrier must have recorded the current schema hash exactly once."""
    from sqlalchemy import text

    from app.core.db import engine

    _require_named_test_database()

    async with engine.connect() as conn:
        rows = (
            await conn.execute(
                text("SELECT content_hash FROM public._pytest_schema_ready")
            )
        ).fetchall()
    hashes = {r[0] for r in rows}
    assert schema_content_hash() in hashes


# --------------------------------------------------------------------------- #
# Task 4: db_session must no longer carry DDL.                                #
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_db_session_fixture_is_ddl_free(db_session):
    """db_session must be a thin session provider now (schema owned by barrier)."""
    from sqlalchemy import text

    import tests.conftest as conftest_mod

    src = inspect.getsource(conftest_mod.db_session.__wrapped__)
    assert "create_all" not in src
    assert "ALTER TABLE" not in src

    got = (
        await db_session.execute(
            text(
                "SELECT 1 FROM information_schema.tables "
                "WHERE table_schema='review' AND table_name='investment_reports'"
            )
        )
    ).first()
    assert got is not None


# --------------------------------------------------------------------------- #
# Task 5: the helper session fixture must also be DDL-free.                   #
# --------------------------------------------------------------------------- #
def test_helper_session_fixture_is_ddl_free():
    import tests._investment_reports_helpers as helpers

    src = inspect.getsource(helpers.session.__wrapped__)
    assert "create_all" not in src
    assert "ADD CONSTRAINT" not in src
    assert "ALTER TABLE" not in src
    assert "create_async_engine" not in src
    assert "TRUNCATE" not in src


# --------------------------------------------------------------------------- #
# Task 6: explicit shared-DB compatibility keeps cleanup/read serialization.   #
# --------------------------------------------------------------------------- #
@pytest.mark.slow
@pytest.mark.asyncio
async def test_concurrent_serialized_access_no_deadlock_escape():
    """Model the REAL fixture invariant and assert it is deadlock-free.

    Normal runs use separate databases and need no cross-worker serialization.
    Explicit shared-DB compatibility still serializes report-family DELETE and
    reads under ``INVESTMENT_REPORTS_TEST_LOCK_ID``. This test drives that
    fallback shape concurrently and asserts nothing escapes.

    The retry buffer for the un-opted-in reader tail is proven independently by
    the ``run_with_deadlock_retry`` unit tests above; asserting "retry alone
    drains a synthetic unlocked-storm" would be inherently probabilistic, so we
    assert the deterministic invariant here instead.
    """
    from sqlalchemy import text

    from tests._investment_reports_helpers import (
        INVESTMENT_REPORTS_TABLES,
        INVESTMENT_REPORTS_TEST_LOCK_ID,
    )

    async with _throwaway_schema_db() as engine:
        async with engine.begin() as conn:
            await apply_test_schema(conn)
        await _drive_hammer(
            engine, text, INVESTMENT_REPORTS_TABLES, INVESTMENT_REPORTS_TEST_LOCK_ID
        )


async def _drive_hammer(
    engine, text, INVESTMENT_REPORTS_TABLES, INVESTMENT_REPORTS_TEST_LOCK_ID
):

    async def _under_advisory_lock(body):
        async def _op():
            async with engine.connect() as guard:
                await guard.execute(
                    text("SELECT pg_advisory_lock(CAST(:lock_id AS bigint))"),
                    {"lock_id": INVESTMENT_REPORTS_TEST_LOCK_ID},
                )
                try:
                    await body()
                finally:
                    await guard.execute(
                        text("SELECT pg_advisory_unlock(CAST(:lock_id AS bigint))"),
                        {"lock_id": INVESTMENT_REPORTS_TEST_LOCK_ID},
                    )

        await run_with_deadlock_retry(_op)

    async def cleanup_cycle():
        async def _body():
            async with engine.begin() as conn:
                for table in reversed(INVESTMENT_REPORTS_TABLES):
                    await conn.execute(text(f'DELETE FROM review."{table.name}"'))

        await _under_advisory_lock(_body)

    async def read_cycle():
        async def _body():
            async with engine.connect() as conn:
                for table in INVESTMENT_REPORTS_TABLES:
                    await conn.execute(
                        text(f'SELECT count(*) FROM review."{table.name}"')
                    )

        await _under_advisory_lock(_body)

    tasks = []
    for _ in range(8):
        tasks.append(cleanup_cycle())
        tasks.append(read_cycle())
    # Must complete without a DeadlockDetectedError propagating.
    await asyncio.gather(*tasks)
