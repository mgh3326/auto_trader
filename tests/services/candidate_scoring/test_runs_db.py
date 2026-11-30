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


def _migrate(conn):
    spec = importlib.util.spec_from_file_location(_MIGRATION.stem, _MIGRATION)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with Operations.context(MigrationContext.configure(conn)):
        module.upgrade()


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
        assert run["cutoff_at"] == cutoff.isoformat()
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
