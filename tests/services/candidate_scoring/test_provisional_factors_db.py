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
        assert run["policy_version"] == "v5"
        validation = run["factor_validation"]
        assert validation["rsi_5m"] == {
            "validation_state": "provisional",
            "source": "research.kr_rsi_5m",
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
        assert validation["intraday_investor_flow"]["source_state"] == "not_collected"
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


async def test_absent_rsi_5m_table_reads_as_not_collected(db_session):
    async with db_session.begin():
        present = await db_session.scalar(
            text("SELECT to_regclass('research.kr_rsi_5m') IS NOT NULL")
        )
        if present:
            pytest.skip("research.kr_rsi_5m exists in this database")
        values = {"000660": {}}
        evidence = await provisional._add_rsi_5m(
            db_session, datetime(2026, 11, 30, tzinfo=UTC), values
        )
        assert values["000660"] == {}
        assert evidence["source_state"] == "not_collected"
        assert evidence["source_reason"] == "source_table_absent"
        assert evidence["symbols"] == {
            "000660": {"reason": "not_collected", "source": None}
        }
        await db_session.rollback()
