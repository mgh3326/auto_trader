"""hk 8874: minute ``source`` format against a throwaway DB (CI only).

Builds the four minute tables with their old closed-list CHECKs under the real
constraint names, applies the migration, and checks that an NH/KB row (a new
broker) is stored in ``public`` and ``research`` while a hyphenated label is
still refused; that the new CHECKs are validated; and that downgrade refuses
while an NH row exists and restores the old list once it is gone. It runs in
one transaction that is rolled back.
"""

from __future__ import annotations

import importlib.util
from datetime import UTC, datetime
from pathlib import Path

import pytest
import pytest_asyncio
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

REPO = Path(__file__).resolve().parents[3]
MIGRATION = REPO / "alembic/versions/20261213_hk8874_minute_source_format.py"

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

T = datetime(2026, 12, 13, 1, 0, tzinfo=UTC)

# Old shape: closed-list CHECKs under the names the real tables carry. Public
# tables take an unnamed CHECK (Postgres names it <table>_source_check); research
# tables name theirs.
_OLD_SHAPE = [
    "CREATE SCHEMA IF NOT EXISTS research",
    "DROP TABLE IF EXISTS public.kr_candles_1m CASCADE",
    "DROP TABLE IF EXISTS public.us_candles_1m CASCADE",
    "DROP TABLE IF EXISTS research.kr_candles_1m CASCADE",
    "DROP TABLE IF EXISTS research.us_candles_1m CASCADE",
    """CREATE TABLE public.kr_candles_1m (
        time timestamptz NOT NULL, symbol text NOT NULL, venue text NOT NULL,
        source text,
        PRIMARY KEY (time, symbol, venue),
        CHECK (source IN ('KIWOOM', 'KIS', 'TOSS', 'UNKNOWN'))
    )""",
    """CREATE TABLE public.us_candles_1m (
        time timestamptz NOT NULL, symbol text NOT NULL, exchange text NOT NULL,
        source text,
        PRIMARY KEY (time, symbol, exchange),
        CHECK (source IN ('KIS', 'TOSS', 'YAHOO', 'UNKNOWN'))
    )""",
    """CREATE TABLE research.kr_candles_1m (
        time_utc timestamptz NOT NULL, symbol text NOT NULL, venue text NOT NULL,
        source text NOT NULL,
        PRIMARY KEY (time_utc, symbol, venue),
        CONSTRAINT ck_research_kr_candles_1m_source
            CHECK (source IN ('KIWOOM', 'KIS', 'TOSS', 'UNKNOWN'))
    )""",
    """CREATE TABLE research.us_candles_1m (
        time_utc timestamptz NOT NULL, symbol text NOT NULL, venue text NOT NULL,
        source text NOT NULL,
        PRIMARY KEY (time_utc, symbol, venue),
        CONSTRAINT ck_research_us_candles_1m_source
            CHECK (source IN ('KIS', 'TOSS', 'YAHOO', 'UNKNOWN'))
    )""",
]

PUBLIC_KR = (
    "INSERT INTO public.kr_candles_1m (time, symbol, venue, source) "
    "VALUES (:t, '005930', 'KRX', :src)"
)
RESEARCH_KR = (
    "INSERT INTO research.kr_candles_1m (time_utc, symbol, venue, source) "
    "VALUES (:t, '005930', 'KRX', :src)"
)
PUBLIC_US = (
    "INSERT INTO public.us_candles_1m (time, symbol, exchange, source) "
    "VALUES (:t, 'NVDA', 'NASD', :src)"
)


def _apply(sync_conn, step: str) -> None:
    spec = importlib.util.spec_from_file_location(f"hk8874_db_{step}", MIGRATION)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    context = MigrationContext.configure(sync_conn)
    with Operations.context(context):
        getattr(migration, step)()


async def _rejected(conn, sql: str, params: dict) -> bool:
    try:
        async with conn.begin_nested():
            await conn.execute(text(sql), params)
    except (IntegrityError, DBAPIError):
        return True
    return False


@pytest_asyncio.fixture
async def conn():
    from app.core.db import engine
    from tests._run_owned_database import validate_run_owned_database_url

    validate_run_owned_database_url(engine.url)
    async with engine.connect() as connection:
        try:
            from tests._research_public import adrop_relation

            for qualified in (
                "public.kr_candles_1m",
                "public.us_candles_1m",
                "research.kr_candles_1m",
                "research.us_candles_1m",
            ):
                await adrop_relation(connection, qualified)
            for statement in _OLD_SHAPE:
                if not statement.startswith("DROP TABLE IF EXISTS"):
                    await connection.execute(text(statement))
            yield connection
        finally:
            await connection.rollback()


async def test_old_list_refuses_nh_and_upgrade_admits_it_but_still_refuses_a_hyphen(
    conn,  # noqa: F811
) -> None:
    assert await _rejected(conn, PUBLIC_KR, {"t": T, "src": "NH"})
    await conn.run_sync(_apply, "upgrade")

    await conn.execute(text(PUBLIC_KR), {"t": T, "src": "NH"})
    await conn.execute(text(PUBLIC_KR), {"t": T.replace(minute=1), "src": "KB"})
    await conn.execute(text(RESEARCH_KR), {"t": T, "src": "NH"})
    await conn.execute(text(PUBLIC_US), {"t": T, "src": "NH"})

    assert await _rejected(conn, PUBLIC_KR, {"t": T.replace(minute=2), "src": "UP-BIT"})
    assert await _rejected(conn, RESEARCH_KR, {"t": T.replace(minute=2), "src": "1NH"})


async def test_new_format_constraints_are_validated(conn) -> None:  # noqa: F811
    await conn.run_sync(_apply, "upgrade")
    rows = (
        await conn.execute(
            text(
                "SELECT conname, convalidated FROM pg_constraint "
                "WHERE conname LIKE '%source_format' AND contype = 'c' ORDER BY conname"
            )
        )
    ).all()
    assert len(rows) == 4
    assert all(row.convalidated for row in rows)


async def test_downgrade_refused_while_a_new_broker_row_exists(conn) -> None:  # noqa: F811
    await conn.run_sync(_apply, "upgrade")
    await conn.execute(text(PUBLIC_KR), {"t": T, "src": "NH"})
    with pytest.raises(DBAPIError) as refused:
        async with conn.begin_nested():
            await conn.run_sync(_apply, "downgrade")
    assert "Cannot restore the closed source list" in str(refused.value)


async def test_downgrade_restores_the_closed_list_once_no_other_value_remains(
    conn,  # noqa: F811
) -> None:
    await conn.run_sync(_apply, "upgrade")
    await conn.execute(text(PUBLIC_KR), {"t": T, "src": "NH"})
    await conn.execute(text("DELETE FROM public.kr_candles_1m"))
    await conn.execute(text("DELETE FROM research.kr_candles_1m"))
    await conn.execute(text("DELETE FROM public.us_candles_1m"))
    await conn.execute(text("DELETE FROM research.us_candles_1m"))

    await conn.run_sync(_apply, "downgrade")
    assert await _rejected(conn, PUBLIC_KR, {"t": T, "src": "NH"})
    assert await _rejected(conn, RESEARCH_KR, {"t": T, "src": "NH"})
    await conn.execute(text(PUBLIC_KR), {"t": T, "src": "KIS"})
