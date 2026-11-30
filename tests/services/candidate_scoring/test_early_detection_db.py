"""CI PostgreSQL coverage for the journal migration and its public readers."""

import importlib.util
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.services.candidate_scoring.early_store import (
    append_detections,
    append_labels,
    report,
)

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]

_MIGRATION = (
    Path(__file__).resolve().parents[3]
    / "alembic/versions/20261130_hk7545_candidate_early.py"
)


def migrate(conn):
    spec = importlib.util.spec_from_file_location(_MIGRATION.stem, _MIGRATION)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    with Operations.context(MigrationContext.configure(conn)):
        module.upgrade()


async def test_first_detection_and_label_are_append_only(db_session):
    detected = datetime(2026, 11, 30, 1, tzinfo=UTC)
    day = date(2026, 11, 30)
    identity = {
        "market": "kr",
        "session_date": day,
        "symbol": "005930",
        "rule": "scored_buy_v1",
    }
    first = {**identity, "detected_at": detected, "payload": {"score": "1"}}
    later = {
        **first,
        "detected_at": detected + timedelta(minutes=1),
        "payload": {"score": "0"},
    }
    label_at = detected + timedelta(minutes=30)
    label = {
        **identity,
        "kind": "30",
        "label_at": label_at,
        "payload": {"max_return": "0.05"},
    }

    async with db_session.begin():
        conn = await db_session.connection()
        await conn.run_sync(migrate)
        assert await append_detections(db_session, [first, later]) == 1
        assert await append_labels(db_session, [label, label]) == 1
        rows = await report(db_session, "kr", day)
        assert [(row["detected_at"], row["payload"]) for row in rows] == [
            (detected.isoformat(), {"score": "1"}),
        ]
        assert rows[0]["labels"]["30"]["max_return"] == "0.05"
        assert datetime.fromisoformat(rows[0]["labels"]["30"]["label_at"]) == label_at
        assert await report(db_session, "us", day) == []
        for table in ("candidate_early_detections", "candidate_early_labels"):
            # The parent must be truncated with its referencing table so the
            # foreign-key check lets PostgreSQL reach the parent trigger.
            truncate_tables = f"review.{table}"
            if table == "candidate_early_detections":
                truncate_tables += ", review.candidate_early_labels"
            for statement in (
                f"UPDATE review.{table} SET payload = payload WHERE false",
                f"DELETE FROM review.{table} WHERE false",
                f"TRUNCATE {truncate_tables}",
            ):
                with pytest.raises(DBAPIError, match="append-only"):
                    async with conn.begin_nested():
                        await conn.execute(text(statement))
