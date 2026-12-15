"""CI PostgreSQL checks for hk 7856 provisional factors and stored evidence."""

import importlib.util
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text

from app.services.candidate_scoring import provisional
from app.services.candidate_scoring.policy import load_policy
from app.services.candidate_scoring.ranking import Candidate, Observation
from app.services.candidate_scoring.runs import append_run, read_run
from tests._research_public import drop_relation, move_to_public

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_MIGRATION = (
    Path(__file__).resolve().parents[3]
    / "alembic/versions/20261130_hk7457_candidate_scoring.py"
)
_FACTORS = (
    "momentum",
    "distance_to_support",
    "rsi",
    "volatility",
    "turnover",
)


def _migrate(conn):
    if conn.execute(
        sa.text("SELECT to_regclass('review.candidate_scoring_runs')")
    ).scalar():
        return
    spec = importlib.util.spec_from_file_location(_MIGRATION.stem, _MIGRATION)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with Operations.context(MigrationContext.configure(conn)):
        module.upgrade()


async def test_run_stores_provisional_validation_and_source(db_session):
    cutoff = datetime(2026, 11, 30, tzinfo=UTC)
    observed = cutoff - timedelta(hours=1)
    candidates = [
        Candidate(
            symbol,
            {
                name: Observation(Decimal(index), observed, observed, "fixture")
                for name in _FACTORS
            },
        )
        for index, symbol in enumerate(("A", "B"), start=1)
    ]
    sources = {
        "rsi_5m": {
            "source": provisional.RSI_5M_SOURCE,
            "source_state": "wired",
            "first_stored_session": observed.date(),
            "first_stored_session_reason": None,
            "source_reason": None,
        },
        "sector_strength": {
            "source": provisional.SECTOR_SOURCE,
            "source_state": "unavailable",
            "first_stored_session": None,
            "first_stored_session_reason": "no_stored_session",
            "source_reason": "not_enough_mapped_sectors",
        },
    }
    async with db_session.begin():
        conn = await db_session.connection()
        await conn.run_sync(_migrate)
        run_id = await append_run(
            db_session,
            "kr",
            cutoff,
            {"buy": candidates},
            load_policy(),
            {
                "holdings": "snapshot_available",
                "holdings_oldest_observed_at": observed.isoformat(),
            },
            sources,
        )
        run = await read_run(db_session, "kr", run_id)

        assert run is not None
        assert run["policy_version"] == "v7"
        validation = run["factor_validation"]
        assert validation["rsi_5m"] == {
            "validation_state": "provisional",
            "source": "candidate_scoring.rsi_5m",
            "source_state": "wired",
            "first_stored_session": observed.date().isoformat(),
            "first_stored_session_reason": None,
            "source_reason": None,
        }
        # The sector evidence is stored verbatim, gate reason included.
        assert validation["sector_strength"] == {
            "validation_state": "provisional",
            "source": "invest_sector_strength",
            "source_state": "unavailable",
            "first_stored_session": None,
            "first_stored_session_reason": "no_stored_session",
            "source_reason": "not_enough_mapped_sectors",
        }
        assert validation["intraday_investor_flow"]["source_state"] == "unavailable"
        # No event_direction evidence was supplied for this run.
        assert validation["event_direction"]["source_state"] == "unavailable"
        assert validation["momentum"]["validation_state"] == "validated"
        # Weights are stored as used: half for a provisional factor.
        assert run["rules"]["buy"]["rsi_5m"]["weight"] == "0.5"
        assert run["rules"]["buy"]["momentum"]["weight"] == "1"
        row = run["buy"][0]
        assert row["factors"]["event_direction"]["reason"] == "missing"
        assert row["factors"]["event_direction"]["observation"] is None
        # hk 7900: the per-row verdict is stored with the row.
        assert row["provisional_factors"]["event_direction"] == {
            "state": "unused",
            "reason": "not_collected",
            "value": None,
            "weight": None,
            "source": None,
            "label": None,
        }
        # The migration's DDL, trigger and row must not outlive this test.
        await db_session.rollback()


async def test_toss_rank_sql_selects_latest_known_same_session(db_session):
    # The test session rolls back the fixture snapshots and any fixture DDL.
    cutoff = datetime(2042, 12, 2, 3, tzinfo=UTC)
    current = cutoff - timedelta(minutes=30)
    prior = current - timedelta(days=1)

    def install_toss(conn):
        if conn.execute(
            text("SELECT to_regclass('public.toss_investor_ranking_snapshots')")
        ).scalar():
            return
        path = _MIGRATION.with_name("20261201_hk7826_toss_flow_tables.py")
        spec = importlib.util.spec_from_file_location(path.stem, path)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        names = (
            "toss_investor_ranking_snapshots",
            "toss_investor_ranking_rows",
            "toss_sector_tree_versions",
            "toss_sectors",
            "toss_sector_members",
            "toss_sector_ranking_snapshots",
            "toss_sector_ranking_rows",
        )
        for name in names:
            drop_relation(conn, f"research.{name}")
        with Operations.context(MigrationContext.configure(conn)):
            module.upgrade()
        # hk 8716: the migration still creates the tables in research.
        move_to_public(conn, *names)

    async def snapshot(investor, side, ranked, received, rows=()):
        snapshot_id = await db_session.scalar(
            text("""
                INSERT INTO public.toss_investor_ranking_snapshots
                    (investor, side, ranked_at, first_received_at, provisional, row_count)
                VALUES (:investor, :side, :ranked, :received, true, :size)
                RETURNING id
            """),
            {
                "investor": investor,
                "side": side,
                "ranked": ranked,
                "received": received,
                "size": len(rows),
            },
        )
        for rank, (symbol, amount) in enumerate(rows, 1):
            await db_session.execute(
                text("""
                    INSERT INTO public.toss_investor_ranking_rows
                        (snapshot_id, rank, symbol, amount_krw, currency)
                    VALUES (:id, :rank, :symbol, :amount, 'KRW')
                """),
                {
                    "id": snapshot_id,
                    "rank": rank,
                    "symbol": symbol,
                    "amount": Decimal(amount),
                },
            )

    conn = await db_session.connection()
    await conn.run_sync(install_toss)
    await snapshot("foreign", "buy", prior, prior, [("HK8116OLD", 100)])
    await snapshot("foreign", "buy", current, current, [("HK8116A", 700)])
    await snapshot("foreign", "sell", current, current)
    await snapshot("institution", "buy", current, current)
    await snapshot("institution", "sell", current, current, [("HK8116A", 200)])
    await snapshot(
        "foreign",
        "buy",
        current + timedelta(minutes=1),
        cutoff,
        [("HK8116A", 9999), ("HK8116LATE", 800)],
    )
    await snapshot("institution", "buy", cutoff, current, [("HK8116LATE", 300)])
    values = {"HK8116A": {}, "HK8116LATE": {}, "HK8116OLD": {}}
    evidence = await provisional._add_investor_flow(db_session, cutoff, values)
    assert values["HK8116A"]["intraday_investor_flow"].value == Decimal(500)
    assert evidence["symbols"]["HK8116LATE"]["reason"] == "time_unproven"
    assert evidence["symbols"]["HK8116OLD"]["reason"] == "not_collected"
    assert evidence["loaded"] == 3
    assert evidence["usable_before_cutoff"] == 1

    next_session = {"HK8116A": {}}
    evidence = await provisional._add_investor_flow(
        db_session, cutoff + timedelta(days=1), next_session
    )
    assert evidence["symbols"]["HK8116A"]["reason"] == "stale"


async def test_first_upbit_minute_uses_earliest_eligible_receipt(db_session):
    query = provisional._FIRST_UPBIT_MINUTE.text.replace("public.crypto_", "crypto_")
    statement = text(
        """
        WITH crypto_instruments(id, venue, product, quote_asset) AS (
            VALUES (1, 'upbit', 'spot', 'KRW'), (2, 'upbit', 'spot', 'KRW'),
                   (3, 'upbit', 'spot', 'USDT'), (4, 'other', 'spot', 'KRW'),
                   (5, 'upbit', 'future', 'KRW')
        ),
        crypto_candles_1m(instrument_id, time, ingested_at, source_event_at) AS (
            VALUES
                (3, 1, 10, 10), (4, 1, 10, 10), (5, 1, 10, 10),
                (1, 2, 20, NULL), (1, 3, 10, 20), (1, 5, 10, NULL),
                (2, 4, 10, 10), (2, 6, 10, 10)
        )
        """
        + query
    )
    assert await db_session.scalar(statement, {"cutoff": 20}) == 4
    assert await db_session.scalar(statement, {"cutoff": 10}) is None


async def test_chart_pattern_reads_latest_pit_event_and_latest_wide_stats(db_session):
    cutoff = datetime(2026, 12, 15, 12, tzinfo=UTC)
    floor = cutoff - timedelta(days=3)
    recent = cutoff - timedelta(hours=2)
    first = floor - timedelta(seconds=1)
    migration_file = _MIGRATION.with_name("20261215_hk9079_pattern_store.py")
    spec = importlib.util.spec_from_file_location(migration_file.stem, migration_file)
    assert spec and spec.loader
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    def create_store(conn):
        for relation in reversed(migration.TABLES):
            drop_relation(conn, relation)
        for statement in (
            migration._CREATE_RUNS,
            migration._CREATE_EVENTS,
            migration._CREATE_STATS,
        ):
            conn.execute(text(statement))

    async def insert_run(at, market="binance", timeframe="1d"):
        return await db_session.scalar(
            text("""
                INSERT INTO public.chart_pattern_runs
                    (market, timeframe, definition_version, computed_at, backfilled, counts)
                VALUES (:market, :timeframe, 'test', :at, false, '{}') RETURNING id
            """),
            {"at": at, "market": market, "timeframe": timeframe},
        )

    async def insert_event(run, symbol, kind, direction, captured, *, state="forming"):
        await db_session.execute(
            text("""
                INSERT INTO public.chart_pattern_events
                  (run_id, market, timeframe, symbol, venue, kind, direction,
                   state, start_at, anchors, definition_version, first_captured_at)
                VALUES (:run, 'binance', '1d', :symbol, 'BINANCE', :kind, :direction,
                         :state, :at,
                        CAST(:anchors AS jsonb), 'test', :at)
            """),
            {
                "run": run,
                "symbol": symbol,
                "kind": kind,
                "direction": direction,
                "at": captured,
                "state": state,
                "anchors": '{"bias": "bullish"}'
                if kind == "rectangle" and state == "forming"
                else "{}",
            },
        )

    async def insert_stats(
        run, kind, direction, count, value, market="binance", timeframe="1d"
    ):
        await db_session.execute(
            text("""
                INSERT INTO public.chart_pattern_stats
                  (run_id, market, timeframe, kind, direction, definition_version,
                   sample_count, expectancy_r_wide, expectancy_r_tight)
                VALUES (:run, :market, :timeframe, :kind, :direction, 'test',
                        :count, :value, 9)
            """),
            {
                "run": run,
                "market": market,
                "timeframe": timeframe,
                "kind": kind,
                "direction": direction,
                "count": count,
                "value": value,
            },
        )

    async with db_session.begin():
        conn = await db_session.connection()
        await conn.run_sync(create_store)
        old_run = await insert_run(first)
        edge_run = await insert_run(floor)
        recent_run = await insert_run(recent)
        cutoff_run = await insert_run(cutoff)
        await insert_event(edge_run, "UP", "rectangle", "up", floor)
        await insert_event(
            recent_run, "NEUTRAL", "rectangle", "up", recent, state="squeeze"
        )
        await insert_event(recent_run, "UP", "bear_flag", "down", cutoff)
        await insert_event(cutoff_run, "UP", "bear_flag", "down", recent)
        await insert_event(recent_run, "DOWN", "bear_flag", "down", recent)
        await insert_event(old_run, "STALE", "rectangle", "up", recent)
        for symbol, kind in [
            ("THIN", "bull_flag"),
            ("NULL", "cup_handle"),
            ("NEGATIVE", "double_top"),
            ("ZERO", "double_bottom"),
        ]:
            await insert_event(edge_run, symbol, "rectangle", "up", floor)
            await insert_event(recent_run, symbol, kind, "up", recent)
            await insert_stats(edge_run, kind, "up", 100, Decimal("2"))
        await insert_stats(edge_run, "rectangle", "up", 100, Decimal("0.5"))
        await insert_stats(recent_run, "rectangle", "up", 100, Decimal("0.8"))
        await insert_stats(cutoff_run, "rectangle", "up", 100, Decimal("99"))
        await insert_stats(recent_run, "bear_flag", "down", 101, Decimal("1.2"))
        other_market = await insert_run(recent, market="upbit")
        await insert_stats(
            other_market, "bear_flag", "down", 101, Decimal("3"), market="upbit"
        )
        other_timeframe = await insert_run(recent, timeframe="4h")
        await insert_stats(
            other_timeframe, "bear_flag", "down", 101, Decimal("3"), timeframe="4h"
        )
        await insert_stats(recent_run, "bear_flag", "up", 101, Decimal("3"))
        await insert_stats(recent_run, "bull_flag", "up", 99, Decimal("1"))
        await insert_stats(recent_run, "cup_handle", "up", 100, None)
        await insert_stats(recent_run, "double_top", "up", 100, Decimal("-0.1"))
        await insert_stats(recent_run, "double_bottom", "up", 100, Decimal("0"))

        observations, evidence = await provisional.read_chart_patterns(
            db_session, "binance", cutoff
        )
        assert observations == {
            "UP": Observation(Decimal("0.8"), floor, recent, "chart_pattern:rectangle"),
            "DOWN": Observation(
                Decimal("-1.2"), recent, recent, "chart_pattern:bear_flag"
            ),
        }
        assert evidence["first_stored_session"] == first.date()
