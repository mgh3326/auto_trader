"""hk 8577 — the board's stored-data SQL and the skip migration (CI database only).

Everything runs inside one rolled-back transaction on the pytest-owned database.
Local runs skip this file; CI owns PostgreSQL.
"""

from __future__ import annotations

import importlib.util
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.order_drafts import board, reader, service
from app.services.order_drafts.vocabulary import DraftCommand
from tests._research_public import amove_to_public

# Research minute tables created inside the same rolled-back transaction.
from tests.test_hk6145_session_minutes_migration_db import _run_step as _minutes_step
from tests.test_hk6145_session_minutes_migration_db import conn  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

MIGRATIONS = Path(__file__).resolve().parents[3] / "alembic" / "versions"
EVENTS = "review.order_draft_events"
#: Wednesday 2026-12-09 10:00 KST.
NOW = datetime(2026, 12, 9, 1, 0, tzinfo=UTC)
MINUTE = timedelta(minutes=1)


def _run(sync_conn, revision: str, step: str) -> None:
    spec = importlib.util.spec_from_file_location(
        revision, MIGRATIONS / f"{revision}.py"
    )
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    with Operations.context(MigrationContext.configure(sync_conn)):
        getattr(migration, step)()


async def _prepare(connection) -> None:
    await connection.execute(text("CREATE SCHEMA IF NOT EXISTS review"))
    await connection.run_sync(_minutes_step, "upgrade")
    for schema in ("research", "public"):
        await connection.execute(
            text(f"DROP TABLE IF EXISTS {schema}.kr_auction_minute_revisions")
        )
    await connection.run_sync(_run, "20261126_hk6757_kr_auction_revisions", "upgrade")
    await amove_to_public(connection, "kr_auction_minute_revisions")
    for table in (EVENTS, "review.order_drafts"):
        await connection.execute(text(f"DROP TABLE IF EXISTS {table} CASCADE"))
    await connection.execute(
        text("DROP FUNCTION IF EXISTS review.reject_order_draft_mutation()")
    )
    await connection.run_sync(_run, "20261207_hk8543_order_drafts", "upgrade")


async def _minute(connection, start: datetime, *, low: str, close: str) -> None:
    await connection.execute(
        text(
            "INSERT INTO public.kr_candles_1m (time, session_date_kst, symbol,"
            " venue, session_segment, source, open, high, low, close, volume, value,"
            " retrieved_at, batch_id) VALUES (:t, '2026-12-09', '005930', 'KRX',"
            " 'KRX_REGULAR', 'KIS', :close, 70500, :low, :close, 1, NULL, :seen,"
            " 'session-minutes-1')"
        ),
        {
            "t": start,
            "low": Decimal(low),
            "close": Decimal(close),
            "seen": start + 2 * MINUTE,
        },
    )


async def test_skip_migration_round_trip_and_event(conn) -> None:  # noqa: F811
    await _prepare(conn)
    insert = (
        f"INSERT INTO {EVENTS} (draft_key, version, kind, actor)"
        " VALUES ('d1', 1, :kind, 'operator:robin')"
    )
    session = AsyncSession(bind=conn, join_transaction_mode="create_savepoint")
    await service.save_draft(
        session,
        DraftCommand(
            draft_key="d1",
            kind="buy",
            account_mode="kis_live",
            market="kr",
            symbol="005930",
            session="krx_regular",
            side="buy",
            valid_until=NOW + timedelta(days=7),
            created_by="dots",
            limit_price="70000",
            quantity="10",
        ),
        now=NOW,
    )
    with pytest.raises(DBAPIError):
        async with conn.begin_nested():
            await conn.execute(text(insert), {"kind": "skipped"})

    revision = "20261209_hk8577_draft_skipped"
    await conn.run_sync(_run, revision, "upgrade")
    await conn.run_sync(_run, revision, "downgrade")
    await conn.run_sync(_run, revision, "upgrade")
    with pytest.raises(DBAPIError):
        async with conn.begin_nested():
            await conn.execute(text(insert), {"kind": "chosen"})

    skipped = await service.skip_draft(
        session, "d1", version=1, actor="operator:robin", reason="later", now=NOW
    )
    assert skipped.open is False
    assert [event.kind for event in skipped.events] == ["skipped"]
    with pytest.raises(DBAPIError, match="cannot downgrade"):
        async with conn.begin_nested():
            await conn.run_sync(_run, revision, "downgrade")
    # Still append-only.
    with pytest.raises(DBAPIError, match="append-only"):
        async with conn.begin_nested():
            await conn.execute(text(f"DELETE FROM {EVENTS}"))


async def test_every_stored_read_runs_against_the_real_schema(conn) -> None:  # noqa: F811
    await _prepare(conn)
    await _minute(conn, NOW - 30 * MINUTE, low="69900", close="70100")
    await _minute(conn, NOW - 2 * MINUTE, low="70050", close="70100")
    session = AsyncSession(bind=conn, join_transaction_mode="create_savepoint")

    price = await reader.read_intraday(
        session, session="krx_regular", symbol="005930", now=NOW
    )
    assert price is not None and price.price == Decimal("70100")
    assert price.observed_at == NOW - MINUTE
    bars = await reader.read_touch_bars(
        session,
        session="krx_regular",
        symbol="005930",
        side="buy",
        limit_price=Decimal("70000"),
        start=NOW - timedelta(hours=1),
        end=NOW,
    )
    assert bars is not None
    assert [bar.start for bar in bars] == [NOW - 30 * MINUTE]

    # Coverage reads every stored minute, whatever its price; a backfilled row
    # is not a first receipt.
    await conn.execute(
        text(
            "INSERT INTO public.kr_candles_1m (time, session_date_kst, symbol,"
            " venue, session_segment, source, open, high, low, close, volume, value,"
            " retrieved_at, batch_id) VALUES (:t, '2026-12-09', '005930', 'KRX',"
            " 'KRX_REGULAR', 'KIS', 70100, 70100, 70100, 70100, 1, NULL, :t,"
            " 'backfill-1')"
        ),
        {"t": NOW - 10 * MINUTE},
    )
    stored = await reader.read_stored_minutes(
        session,
        session="krx_regular",
        symbol="005930",
        start=NOW - timedelta(hours=1),
        end=NOW,
    )
    assert stored == {NOW - 30 * MINUTE, NOW - 2 * MINUTE}

    # Every other statement must execute: ``None`` would mean a failed read.
    for name, symbol, side in (
        ("us_pre", "NVDA", "buy"),
        ("us_regular", "NVDA", "sell"),
        ("us_day", "NVDA", "buy"),
        ("nxt_after", "005930", "sell"),
        ("crypto_24h", "KRW-BTC", "buy"),
    ):
        assert (
            await reader.read_touch_bars(
                session,
                session=name,
                symbol=symbol,
                side=side,
                limit_price=Decimal("1"),
                start=NOW - timedelta(hours=1),
                end=NOW,
            )
            is not None
        ), name
        assert (
            await reader.read_stored_minutes(
                session,
                session=name,
                symbol=symbol,
                start=NOW - timedelta(hours=1),
                end=NOW,
            )
            is not None
        ), name
    for statement, params in (
        (reader._UPBIT_PRICE, {"symbol": "KRW-BTC", "since": NOW, "last": NOW}),
        (
            reader.price_statement("us_regular"),
            {"symbol": "NVDA", "segment": "US_REGULAR", "since": NOW, "last": NOW},
        ),
        (reader._KR_DAILY.text, {"symbol": "005930", "since": NOW, "ceiling": NOW}),
        (reader._US_DAILY.text, {"symbol": "NVDA", "since": NOW, "ceiling": NOW}),
        (reader._CASH.text, {"series": "kis:kis_live:%"}),
    ):
        await conn.execute(text(statement), params)

    await service.save_draft(
        session,
        DraftCommand(
            draft_key="d1",
            kind="buy",
            account_mode="kis_live",
            market="kr",
            symbol="005930",
            session="krx_regular",
            side="buy",
            valid_until=NOW + timedelta(days=7),
            created_by="dots",
            limit_price="70000",
            quantity="10",
        ),
        now=NOW,
    )
    groups = await service.list_drafts(session, open_only=True, now=NOW)
    view = await board.board_view(session, groups, groups, now=NOW)
    draft = view["groups"][0]["drafts"][0]
    assert (draft["status"], draft["status_reason"]) == (
        "price_wait",
        "price_outside_limit",
    )
    assert [entry["account_mode"] for entry in view["cash"]] == ["kis_live"]
