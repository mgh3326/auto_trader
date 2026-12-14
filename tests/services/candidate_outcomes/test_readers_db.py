"""CI-only: every candidate-outcome SELECT runs against the PostgreSQL schema.

Tables the shared test schema does not hold are created from their own migration
inside one transaction that is rolled back.
"""

from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import text

from app.services.candidate_outcomes import readers, records, report
from app.services.retro_v1.envelope import read_snapshot
from tests._research_public import adrop_relation, amove_to_public
from tests.services.retro_v1.test_session_observation_db import (
    _create_table_sql,
    _upgrade,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

NOW = datetime(2026, 12, 5, 1, tzinfo=UTC)
FROM_CREATE_STATEMENT = (
    ("research.kr_candles_1m", "20260803_research_kr_candles.py"),
    ("research.kr_auction_minute_revisions", "20261126_hk6757_kr_auction_revisions.py"),
    ("research.us_candles_1m", "20261124_hk6145_session_minutes.py"),
    ("public.upbit_minute_collection_coverage", "20261129_hk7266_squeeze_timing.py"),
)
FROM_UPGRADE = (
    ("review.candidate_scoring_runs", "20261130_hk7457_candidate_scoring.py"),
    ("public.strategy_registry_current", "20261130_hk7454_registry.py"),
    ("public.upbit_execution_pilot_events", "20261129_hk7372_upbit_pilot.py"),
    ("review.kis_live_p2_nxt_events", "20261129_hk7373_kis_live_p2_nxt.py"),
)


# hk 8716: the migration that created a table still creates it in research; the
# readers under test use the public name after the move.
MOVED = {"research.kr_auction_minute_revisions": "public.kr_auction_minute_revisions"}


async def _absent(session, table: str) -> bool:
    return (
        await session.scalar(text("SELECT to_regclass(:name)"), {"name": table})
    ) is None


async def test_every_candidate_read_runs_against_the_schema(db_session):
    try:
        await db_session.execute(text("CREATE SCHEMA IF NOT EXISTS research"))
        for table, migration in FROM_CREATE_STATEMENT:
            if await _absent(db_session, MOVED.get(table, table)):
                await adrop_relation(await db_session.connection(), table)
                await db_session.execute(text(_create_table_sql(migration, table)))
                if table in MOVED:
                    await amove_to_public(
                        await db_session.connection(), table.split(".")[1]
                    )
        for table, migration in FROM_UPGRADE:
            if await _absent(db_session, table):
                connection = await db_session.connection()
                await connection.run_sync(_upgrade, migration)

        key = records.order_key(
            broker="kis",
            account_mode="mock",
            symbol="123456",
            side="buy",
            currency="KRW",
            order_no="1",
            sent_at=NOW,
        )
        for market in ("kr", "kr_nxt", "us", "upbit"):
            await readers.read_batch_run_ids(
                db_session,
                market,
                NOW,
                start_date=None,
                end_date=None,
                run_id=None,
                batch_id=None,
            )
            await readers.read_runs(
                db_session,
                market,
                "kr",
                NOW,
                run_ids={"11111111-1111-4111-8111-111111111111"},
                start_date=date(2026, 12, 1),
                end_date=date(2026, 12, 5),
                dated=True,
                probe=5,
            )
            await readers.read_fill_bars(
                db_session,
                market,
                "123456",
                start=NOW - timedelta(hours=1),
                end=NOW,
                cutoff_at=NOW - timedelta(days=1),
                evaluated_at=NOW,
            )
        # The US bar read only runs once a listing is proven; execute it directly.
        await db_session.execute(
            readers._US_FILL_BARS,
            {
                "symbol": "AAPL",
                "venue": "NASD",
                "start": NOW - timedelta(hours=1),
                "end": NOW,
                "evaluated_at": NOW,
            },
        )
        runs = {"11111111-1111-4111-8111-111111111111"}
        await readers.read_plans(db_session, "kr", runs, NOW)
        await readers.read_planned_runs(db_session, "kr", runs, NOW)
        await readers.read_siblings(db_session, "kr", [1], NOW)
        await readers.read_mock_legs(db_session, [1])
        await readers.read_intent_children(db_session, [1], NOW)
        await readers.read_kis_mock_ledger(db_session, {"intent-gateway:lps:x"})
        await readers.read_kis_live_ledger(db_session, {"1"})
        await readers.read_toss_ledger(db_session, {"1"})
        await readers.read_ledger_fills(db_session, {key}, NOW)
        await readers.read_upbit_pilot(db_session, [1], NOW)
        await readers.read_nxt_pilot(db_session, [1], NOW)
        await readers.read_live_strategies(db_session, "us")
    finally:
        await db_session.rollback()


async def test_a_guarded_read_works_inside_the_read_only_snapshot(db_session):
    sources: dict[str, str] = {}
    async with read_snapshot(db_session):
        found = await report._guarded(
            db_session,
            sources,
            "mock_strategy_orders",
            lambda: readers.read_mock_legs(db_session, [-1]),
            None,
        )
    assert (found, sources) == ([], {"mock_strategy_orders": "ok"})
