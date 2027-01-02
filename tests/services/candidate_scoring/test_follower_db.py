"""CI PostgreSQL check of receipt cutoffs and the tracked-symbol boundary."""

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from app.services.candidate_scoring.changes import detect_changes
from scripts import candidate_scoring_follower as follower
from tests._research_public import adrop_relation, amove_to_public
from tests._run_owned_database import validate_run_owned_database_url
from tests.services.candidate_scoring.test_runs_db import _migrate
from tests.test_hk6145_session_minutes_migration_db import _run_step, conn  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
_REGISTRY_MIGRATION = (
    Path(__file__).resolve().parents[3] / "alembic/versions/20261130_hk7454_registry.py"
)


async def test_receipts_and_revisions_trigger_only_tracked_symbols(conn):  # noqa: F811
    if not await conn.scalar(
        text("SELECT to_regclass('public.operator_watchlist_history')")
    ):
        await conn.run_sync(_migrate, path=_REGISTRY_MIGRATION)

    since = datetime(2026, 11, 30, 1, tzinfo=UTC)
    old = since - timedelta(days=3)
    cutoff = since + timedelta(minutes=5)
    recent = since + timedelta(minutes=1)
    await conn.execute(
        text("""
        INSERT INTO public.kr_candles_1m (
            time, session_date_kst, symbol, venue, session_segment, source,
            open, high, low, close, volume, value, retrieved_at, batch_id
        ) VALUES
            (:old, '2026-11-27', 'HK7911BAR', 'KRX', 'KRX_REGULAR', 'KIS', 1,1,1,1,1,1,
             :recent, 'fixture'),
            (:recent, '2026-11-30', 'HK7911OTHER', 'KRX', 'KRX_REGULAR', 'KIS', 1,1,1,1,1,1,
             :recent, 'fixture'),
            (:recent, '2026-11-30', 'HK7911PROVIDER', 'KRX', 'KRX_REGULAR', 'KIS', 1,1,1,1,1,1,
             :old, 'fixture')
    """),
        {"old": old, "recent": recent},
    )
    await conn.execute(
        text("""
        INSERT INTO public.market_events
            (category, market, event_date, source, source_event_id, symbols, first_received_at)
        VALUES ('earnings', 'kr', '2026-11-28', 'fixture', 'hk7911:event', ARRAY['HK7911EVENT'], :old)
    """),
        {"old": old},
    )
    await conn.execute(
        text("""
        INSERT INTO public.market_event_revisions
            (source, category, market, source_event_id, revision_seq, content_hash,
             observed_at, provider_updated_at)
        VALUES ('fixture', 'earnings', 'kr', 'hk7911:event', 2, 'fixture', :recent, :old)
    """),
        {"recent": recent, "old": old},
    )
    base = {
        "run_id": "11111111-1111-1111-1111-111111111111",
        "cutoff_at": since.isoformat(),
        "sell": [{"symbol": "HK7911PROVIDER"}],
    }
    async with AsyncSession(bind=conn) as db:
        assert await detect_changes(db, "kr", base, cutoff) is None
        await db.execute(
            text("""
            INSERT INTO public.operator_watchlist_history
                (market, symbol, budget_krw, allowed_side, actor, reason, recorded_at)
            VALUES ('kr', 'HK7911EVENT', 1000, 'sell', 'operator:test', 'fixture', :old)
        """),
            {"old": old},
        )
        base["buy"] = [{"symbol": "HK7911BAR"}]
        assert await detect_changes(db, "kr", base, cutoff) == {
            "kind": "change",
            "base_run_id": base["run_id"],
            "sources": ["public.kr_candles_1m", "public.market_event_revisions"],
            "symbols": 2,
        }


async def test_legacy_event_symbol_and_auction_correction_trigger(conn, monkeypatch):  # noqa: F811
    from unittest.mock import AsyncMock

    from app.services.candidate_scoring import inputs

    monkeypatch.setattr(inputs, "read_watchlist", AsyncMock(return_value=[]))
    since = datetime(2026, 11, 30, 1, tzinfo=UTC)
    seen = since + timedelta(minutes=1)
    await conn.execute(
        text("""
        INSERT INTO public.market_events
            (category, market, event_date, source, source_event_id, symbol, first_received_at)
        VALUES ('earnings', 'kr', '2026-11-28', 'fixture', 'hk7911:legacy', '005930', :seen)
    """),
        {"seen": seen},
    )
    # The real correction relation is present on a migrated database, with
    # a series of auction evidence columns irrelevant to this query.
    if not await conn.scalar(
        text("SELECT to_regclass('public.kr_auction_minute_revisions')")
    ):
        await adrop_relation(conn, "research.kr_auction_minute_revisions")
        await conn.run_sync(
            _migrate,
            path=_REGISTRY_MIGRATION.with_name(
                "20261126_hk6757_kr_auction_revisions.py"
            ),
        )
        await amove_to_public(conn, "kr_auction_minute_revisions")
    await conn.execute(
        text("""
        INSERT INTO public.kr_auction_minute_revisions
            (time_utc, symbol, venue, open, high, low, close, volume, revised_at)
        VALUES (:seen, '005930', 'KRX', 1, 1, 1, 1, 1, :seen)
    """),
        {"seen": seen},
    )
    async with AsyncSession(bind=conn) as db:
        trigger = await detect_changes(
            db,
            "kr",
            {
                "run_id": "11111111-1111-1111-1111-111111111111",
                "cutoff_at": since.isoformat(),
                "buy": [{"symbol": "005930"}],
            },
            since + timedelta(minutes=5),
        )
    assert trigger["sources"] == [
        "public.kr_auction_minute_revisions",
        "public.market_events",
    ]
    assert trigger["symbols"] == 1


async def test_revision_can_remove_the_only_tracked_symbol(conn, monkeypatch):  # noqa: F811
    from unittest.mock import AsyncMock

    from app.services.candidate_scoring import inputs

    monkeypatch.setattr(inputs, "read_watchlist", AsyncMock(return_value=[]))
    await conn.run_sync(_run_step, "upgrade")
    since = datetime(2026, 11, 30, 15, tzinfo=UTC)
    old, recent = since - timedelta(minutes=1), since + timedelta(minutes=1)
    await conn.execute(
        text("""
        INSERT INTO public.market_events
            (category, market, event_date, source, source_event_id, symbol, first_received_at)
        VALUES ('earnings', 'us', '2026-11-30', 'benzinga', 'hk7911:move', 'UNTRACKED', :old)
    """),
        {"old": old},
    )
    await conn.execute(
        text("""
        INSERT INTO public.market_event_revisions
            (source, category, market, source_event_id, revision_seq, content_hash,
             observed_at, raw_payload_json)
        VALUES
            ('benzinga', 'earnings', 'us', 'hk7911:move', 1, 'old', :old, '{"ticker":"BRK-B"}'),
            ('benzinga', 'earnings', 'us', 'hk7911:move', 2, 'new', :recent, '{"ticker":"UNTRACKED"}')
    """),
        {"old": old, "recent": recent},
    )
    async with AsyncSession(bind=conn) as db:
        trigger = await detect_changes(
            db,
            "us",
            {
                "run_id": "11111111-1111-1111-1111-111111111111",
                "cutoff_at": since.isoformat(),
                "buy": [{"symbol": "BRK.B"}],
            },
            since + timedelta(minutes=5),
        )
    assert trigger["sources"] == ["public.market_event_revisions"]
    assert trigger["symbols"] == 1


async def test_postgres_receipt_committed_after_run_baseline_is_detected(
    conn,  # noqa: F811
    monkeypatch,
):
    import json
    from unittest.mock import AsyncMock

    from app.core.db import engine
    from app.services.candidate_scoring import inputs
    from app.services.candidate_scoring.changes import RECEIPT_FIELD, receipt_digests

    monkeypatch.setattr(inputs, "read_watchlist", AsyncMock(return_value=[]))
    since = datetime(2026, 11, 30, 1, tzinfo=UTC)
    seen = since - timedelta(seconds=1)
    marker = "hk7911:late-commit"
    base = {
        "run_id": "11111111-1111-1111-1111-111111111111",
        "cutoff_at": since.isoformat(),
        "buy": [{"symbol": "HK7911LATE"}],
    }
    async with (
        engine.connect() as writer,
        engine.connect() as run_store,
        AsyncSession(bind=conn) as db,
    ):
        await run_store.execute(
            text(
                "CREATE TEMP TABLE follower_baseline (payload jsonb) ON COMMIT PRESERVE ROWS"
            )
        )
        await writer.execute(
            text("""
            INSERT INTO public.market_events
                (category, market, event_date, source, source_event_id, symbol, first_received_at)
            VALUES ('earnings', 'kr', '2026-11-28', 'fixture', :marker, 'HK7911LATE', :seen)
        """),
            {"seen": seen, "marker": marker},
        )
        baseline = await receipt_digests(db, "kr", {"HK7911LATE"}, since)
        assert baseline["sources"]["public.market_events"] == {}
        await run_store.execute(
            text("INSERT INTO follower_baseline VALUES (CAST(:payload AS jsonb))"),
            {"payload": json.dumps(baseline)},
        )
        await run_store.commit()
        await writer.commit()
        try:
            base[RECEIPT_FIELD] = await run_store.scalar(
                text("SELECT payload FROM follower_baseline")
            )
            next_cutoff = since + timedelta(minutes=5)
            trigger = await detect_changes(db, "kr", base, next_cutoff)
            assert trigger["sources"] == ["public.market_events"]
            base["cutoff_at"] = next_cutoff.isoformat()
            base[RECEIPT_FIELD] = await receipt_digests(
                db, "kr", {"HK7911LATE"}, next_cutoff
            )
            assert (
                await detect_changes(db, "kr", base, next_cutoff + timedelta(minutes=5))
                is None
            )
        finally:
            await writer.execute(
                text(
                    "DELETE FROM public.market_events WHERE source_event_id = :marker"
                ),
                {"marker": marker},
            )
            await writer.commit()
            await run_store.execute(text("DROP TABLE follower_baseline"))
            await run_store.commit()


async def test_follower_takes_the_lock_again_after_its_backend_is_ended(monkeypatch):
    """hk 12513: pg_terminate_backend during a run, then one more whole pass."""
    from app.core.config import settings

    database_url = validate_run_owned_database_url(settings.DATABASE_URL)
    engine = create_async_engine(database_url, poolclass=NullPool)
    ticks: list[tuple[str, int]] = []
    waits: list[float] = []

    async def advisory_locks(pid: int) -> int:
        async with engine.connect() as other:
            return await other.scalar(
                text(
                    "SELECT count(*) FROM pg_locks "
                    "WHERE pid = :pid AND locktype = 'advisory' AND granted"
                ),
                {"pid": pid},
            )

    async def tick(db, _redis, market, _policy, _cutoff, stop):
        pid = await db.scalar(text("SELECT pg_backend_pid()"))
        ticks.append((market, pid))
        assert await advisory_locks(pid) == 1
        if len(ticks) == 1:
            async with engine.connect() as other:
                # The timeout makes the call wait until the backend has gone.
                assert await other.scalar(
                    text("SELECT pg_terminate_backend(:pid, 5000)"), {"pid": pid}
                )
            await db.execute(text("SELECT 1"))  # raises on the ended backend
        if len(ticks) == 3:
            stop.set()

    async def wait(_stop, seconds):
        waits.append(seconds)
        assert len(waits) < 5, "the follower did not reconnect"

    monkeypatch.setattr(follower, "_tick", tick)
    try:
        code = await follower.follow_reconnecting(
            engine,
            None,
            ["upbit", "binance"],
            None,
            asyncio.Event(),
            f"hk12513-{uuid4()}",
            wait=wait,
        )
    finally:
        await engine.dispose()

    assert code == 0
    assert waits == [30]
    (_, ended), (first, new), (second, same) = ticks
    assert (first, second) == ("upbit", "binance")
    assert new == same != ended
