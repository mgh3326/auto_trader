"""CI PostgreSQL check of the real append-only migration and query path."""

import importlib.util
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.services.candidate_scoring.policy import load_policy
from app.services.candidate_scoring.ranking import Candidate, Observation
from app.services.candidate_scoring.runs import append_run, read_run, top_candidates

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_MIGRATION = (
    Path(__file__).resolve().parents[3]
    / "alembic/versions/20261130_hk7457_candidate_scoring.py"
)


def _migrate(conn, direction="upgrade"):
    spec = importlib.util.spec_from_file_location(_MIGRATION.stem, _MIGRATION)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with Operations.context(MigrationContext.configure(conn)):
        getattr(module, direction)()


async def test_run_round_trip_and_append_only(db_session):
    cutoff = datetime(2026, 11, 30, tzinfo=UTC)
    observed = cutoff - timedelta(hours=1)
    candidates = [
        Candidate(
            symbol,
            {"momentum": Observation(Decimal(value), observed, observed, "fixture")},
        )
        for symbol, value in (("A", 1), ("B", 2))
    ]
    policy = load_policy()
    async with db_session.begin():
        conn = await db_session.connection()
        await conn.run_sync(_migrate)
        run_id = await append_run(
            db_session,
            "us",
            cutoff,
            {"buy": candidates, "sell": candidates},
            policy,
            {"holdings": "snapshot_available"},
        )
        run = await read_run(db_session, "us", run_id)
        assert run is not None
        assert run["run_id"] == str(run_id)
        assert run["cutoff_at"] == run["as_of"] == cutoff.isoformat()
        assert (run["market"], run["venue"], run["session"]) == ("us", "US", "closed")
        with pytest.raises(DBAPIError, match="cannot downgrade with stored"):
            async with db_session.begin_nested():
                await conn.run_sync(_migrate, "downgrade")
        assert (await read_run(db_session, "us")) == run
        assert (await read_run(db_session, "kr", run_id)) is None
        top = top_candidates(run, 1)
        assert top["buy"][0]["symbol"] == "B"
        assert top["sell"][0]["symbol"] == "A"
        assert (
            top["buy"][0]["factors"]["momentum"]["observation"]["first_observed_at"]
            == observed.isoformat()
        )
        for sql in (
            "UPDATE review.candidate_scoring_runs SET id = id WHERE false",
            "DELETE FROM review.candidate_scoring_runs WHERE false",
            "TRUNCATE review.candidate_scoring_runs",
        ):
            with pytest.raises(
                DBAPIError, match="candidate scoring runs are append-only"
            ):
                async with db_session.begin_nested():
                    await db_session.execute(text(sql))
        await db_session.rollback()


async def test_kr_momentum_uses_collection_clock_for_rows_without_us_receipt(
    db_session,
):
    from app.models.invest_momentum_event_snapshot import InvestMomentumEventSnapshot
    from app.services.candidate_scoring.inputs import _MOMENTUM

    cutoff = datetime(2040, 4, 3, 2, tzinfo=UTC)
    observed = cutoff - timedelta(minutes=5)
    async with db_session.begin():
        for symbol, collected in (("123451", observed), ("123452", cutoff)):
            db_session.add(
                InvestMomentumEventSnapshot(
                    symbol=symbol,
                    market="kr",
                    source="naver_stock",
                    surface="kr:naver:rise",
                    order_type="up",
                    rank=1,
                    snapshot_at=observed,
                    trading_date=observed.date(),
                    collected_at=collected,
                    created_at=observed,
                    updated_at=observed,
                )
            )
        await db_session.flush()
        symbols = (
            (
                await db_session.execute(
                    _MOMENTUM,
                    {
                        "market": "kr",
                        "floor": cutoff - timedelta(days=1),
                        "cutoff": cutoff,
                    },
                )
            )
            .scalars()
            .all()
        )
        assert symbols == ["123451"]
        await db_session.rollback()


async def test_schedule_uses_persisted_version_available_before_cutoff(db_session):
    from app.models.market_events import MarketEvent
    from app.services.candidate_scoring.non_price import add_non_price

    cutoff = datetime(2026, 11, 30, 18, tzinfo=UTC)
    observed = cutoff - timedelta(minutes=5)
    values = {"SCORING_KNOWN": {}, "SCORING_REVISED": {}}
    async with db_session.begin():
        for symbol, updated in zip(values, (observed, cutoff), strict=True):
            db_session.add(
                MarketEvent(
                    source="finnhub",
                    category="earnings",
                    market="us",
                    symbol=symbol,
                    event_date=cutoff.date() + timedelta(days=3),
                    status="scheduled",
                    created_at=observed,
                    updated_at=updated,
                )
            )
        await db_session.flush()
        await add_non_price(db_session, "us", cutoff, values)
        known = values["SCORING_KNOWN"]["earnings_distance"]
        assert (known.value, known.event_at, known.first_observed_at) == (
            3,
            observed,
            observed,
        )
        assert "earnings_distance" not in values["SCORING_REVISED"]
        await db_session.rollback()
