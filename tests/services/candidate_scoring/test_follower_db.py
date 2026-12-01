"""CI PostgreSQL check of receipt cutoffs and the tracked-symbol boundary."""

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.candidate_scoring.changes import detect_changes
from tests.services.candidate_scoring.test_runs_db import _migrate
from tests.test_hk6145_session_minutes_migration_db import conn  # noqa: F401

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
        INSERT INTO research.kr_candles_1m (
            time_utc, session_date_kst, symbol, venue, session_segment, source,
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
            "sources": ["public.market_event_revisions", "research.kr_candles_1m"],
            "symbols": 2,
        }
