"""CI PostgreSQL check of the attempt record: the migration, its guards and reads."""

import importlib.util
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.services.candidate_scoring import attempts
from app.services.candidate_scoring.policy import load_policy
from app.services.candidate_scoring.ranking import Candidate, Observation
from app.services.candidate_scoring.runs import append_run

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_VERSIONS = Path(__file__).resolve().parents[3] / "alembic/versions"
_RUNS = _VERSIONS / "20261130_hk7457_candidate_scoring.py"
_ATTEMPTS = _VERSIONS / "20261202_hk8012_scoring_attempts.py"
CUTOFF = datetime(2026, 12, 2, tzinfo=UTC)


def _migrate(conn, direction="upgrade", path=_ATTEMPTS):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with Operations.context(MigrationContext.configure(conn)):
        getattr(module, direction)()


async def _run(db_session) -> object:
    observed = CUTOFF - timedelta(hours=1)
    candidate = Candidate(
        "A",
        {
            name: Observation(Decimal(1), observed, observed, "fixture")
            for name in (
                "momentum",
                "rsi",
                "volatility",
                "distance_to_support",
                "turnover",
                "earnings_distance",
                "news_direction",
            )
        },
    )
    return await append_run(
        db_session,
        "us",
        CUTOFF,
        {"buy": [candidate], "sell": []},
        load_policy(),
        {
            "holdings": "snapshot_available",
            "holdings_oldest_observed_at": observed.isoformat(),
        },
        receipt_state={
            "tracked": ["A"],
            "sources": {},
            "last_received_at": (CUTOFF - timedelta(minutes=3)).isoformat(),
        },
    )


async def test_failed_attempt_is_recorded_and_read_back_beside_the_run(db_session):
    async with db_session.begin():
        conn = await db_session.connection()
        await conn.run_sync(_migrate, "upgrade", _RUNS)
        await conn.run_sync(_migrate)
        run_id = await _run(db_session)
        started = datetime.now(UTC)
        await attempts._insert(
            db_session,
            "us",
            "schedule",
            CUTOFF + timedelta(minutes=5),
            started,
            "failed",
            exc=ValueError("boom"),
        )
        status = await attempts.read_scoring_status(db_session, "us")
        assert status["latest_run"]["run_id"] == str(run_id)
        assert (
            status["latest_run"]["last_input_received_at"]
            == (CUTOFF - timedelta(minutes=3)).isoformat()
        )
        failed = status["latest_failed_attempt"]
        assert failed["failure_reason"] == "build_error"
        assert failed["exception_class"] == "ValueError"
        assert failed["run_id"] is None
        assert status["latest_attempt"] == failed
        assert (await attempts.read_scoring_status(db_session, "kr"))[
            "latest_run"
        ] is None
        await db_session.rollback()


async def test_attempts_are_append_only_and_shape_checked(db_session):
    async with db_session.begin():
        conn = await db_session.connection()
        await conn.run_sync(_migrate, "upgrade", _RUNS)
        await conn.run_sync(_migrate)
        run_id = await _run(db_session)
        now = datetime.now(UTC)
        await attempts._insert(
            db_session, "us", "schedule", CUTOFF, now, "stored", run_id=run_id
        )
        for sql in (
            "UPDATE review.candidate_scoring_attempts SET id = id WHERE false",
            "DELETE FROM review.candidate_scoring_attempts WHERE false",
            "TRUNCATE review.candidate_scoring_attempts",
        ):
            with pytest.raises(DBAPIError, match="attempts are append-only"):
                async with db_session.begin_nested():
                    await db_session.execute(text(sql))
        # A failed attempt may not name a run; a stored one must.
        with pytest.raises(IntegrityError):
            async with db_session.begin_nested():
                await db_session.execute(
                    text("""
                    INSERT INTO review.candidate_scoring_attempts
                    (id, market, trigger_kind, cutoff_at, started_at, finished_at,
                     outcome, failure_reason, exception_class, run_id)
                    VALUES (gen_random_uuid(), 'us', 'schedule', now(), now(), now(),
                            'failed', 'build_error', 'X', :run)
                """),
                    {"run": run_id},
                )
        with pytest.raises(DBAPIError, match="cannot downgrade with stored"):
            async with conn.begin_nested():
                await conn.run_sync(_migrate, "downgrade")
        await db_session.rollback()
