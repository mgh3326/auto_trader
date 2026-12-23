"""hk 9911 behavior: superusers are exempt from the market-events writer update guard.

CI only: the test database has no migration history, so the guard chain is
applied inside this test's transaction and rolled back afterwards.
"""

from __future__ import annotations

import runpy
from pathlib import Path

import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

VERSIONS = Path(__file__).resolve().parents[1] / "alembic" / "versions"
# Trigger chain that installs the market_events guard, then this revision.
CHAIN = (
    "20261221_hk9607_notice_grants.py",
    "20261221_hk9648_event_updates.py",
    "20261222_hk9663_ksd_updates.py",
    "20261222_hk9670_benzinga.py",
    "20261223_hk9911_writer_guard.py",
)
WRITER_REJECTED = "at_marketdata_writer may update only crypto notice"
COLUMN_REJECTED = (
    "at_marketdata_writer update changes a column outside the source allowlist"
)


def _upgrade_chain(sync_conn) -> None:
    with Operations.context(MigrationContext.configure(sync_conn)):
        for path in CHAIN:
            runpy.run_path(str(VERSIONS / path))["upgrade"]()


@pytest_asyncio.fixture
async def guarded_connection():
    from app.core.db import engine
    from tests._run_owned_database import validate_run_owned_database_url

    validate_run_owned_database_url(engine.url)
    async with engine.connect() as connection:
        try:
            await connection.run_sync(_upgrade_chain)
            # Serialize concurrent CI workers that create the cluster-wide role; the
            # transaction-scoped lock is released by the rollback below.
            await connection.execute(
                text("SELECT pg_advisory_xact_lock(hashtext('hk9911_writer_role'))")
            )
            await connection.execute(
                text(
                    """
                    DO $$ BEGIN
                        IF NOT EXISTS (
                            SELECT 1 FROM pg_roles WHERE rolname = 'at_marketdata_writer'
                        ) THEN
                            CREATE ROLE at_marketdata_writer NOLOGIN;
                        END IF;
                    END $$
                    """
                )
            )
            await connection.execute(
                text(
                    "GRANT SELECT, UPDATE ON public.market_events "
                    "TO at_marketdata_writer"
                )
            )
            yield connection
        finally:
            await connection.rollback()


async def _insert_event(
    conn, *, source: str, category: str, market: str, key: str
) -> int:
    result = await conn.execute(
        text(
            """
            INSERT INTO public.market_events
                (category, market, source, source_event_id, event_date, title)
            VALUES (:category, :market, :source, :key, DATE '2026-12-23', 'before')
            RETURNING id
            """
        ),
        {"category": category, "market": market, "source": source, "key": key},
    )
    return int(result.scalar_one())


async def _set_title(conn, event_id: int) -> int:
    result = await conn.execute(
        text("UPDATE public.market_events SET title = 'after' WHERE id = :id"),
        {"id": event_id},
    )
    return result.rowcount


async def test_superuser_session_updates_a_calendar_row(guarded_connection) -> None:
    conn = guarded_connection
    superuser = (
        await conn.execute(
            text("SELECT rolsuper FROM pg_roles WHERE rolname = current_user")
        )
    ).scalar_one()
    assert superuser is True

    calendar_id = await _insert_event(
        conn,
        source="tradingview_calendar",
        category="economic",
        market="global",
        key="hk9911-calendar",
    )
    assert await _set_title(conn, calendar_id) == 1


async def test_writer_keeps_its_guard_on_calendar_and_column_rules(
    guarded_connection,
) -> None:
    conn = guarded_connection
    calendar_id = await _insert_event(
        conn,
        source="tradingview_calendar",
        category="economic",
        market="global",
        key="hk9911-calendar-writer",
    )
    notice_id = await _insert_event(
        conn,
        source="upbit_notice",
        category="crypto_exchange_notice",
        market="crypto",
        key="hk9911-notice",
    )

    await conn.execute(text("SET ROLE at_marketdata_writer"))
    with pytest.raises(DBAPIError, match=WRITER_REJECTED):
        async with conn.begin_nested():
            await _set_title(conn, calendar_id)

    # An allowed column of an allowed source still passes for the writer.
    assert await _set_title(conn, notice_id) == 1

    # A column outside the notice allowlist is rejected for the writer.
    with pytest.raises(DBAPIError, match=COLUMN_REJECTED):
        async with conn.begin_nested():
            await conn.execute(
                text("UPDATE public.market_events SET market = 'kr' WHERE id = :id"),
                {"id": notice_id},
            )
    await conn.execute(text("RESET ROLE"))
