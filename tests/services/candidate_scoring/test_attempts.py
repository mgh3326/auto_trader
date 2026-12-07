"""Database-free checks of the scoring attempt record (hk 8012).

A failed build must leave a failed attempt with its reason and no run; the HTTP
read and the MCP tool must return the same latest run and unresolved failure.
"""

import re
from contextlib import asynccontextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import OperationalError

from app.core.config import settings
from app.core.db import get_db
from app.mcp_server.tooling import candidate_scoring_registration as mcp_tool
from app.middleware.auth import AuthMiddleware
from app.routers import candidate_scoring
from app.services.candidate_scoring import attempts, changes, level_plans
from app.services.candidate_scoring.policy import load_policy
from app.services.candidate_scoring.runs import top_candidates

RUN_ID = UUID("22222222-2222-4222-8222-222222222222")
T0 = datetime(2026, 12, 1, 22, 52, tzinfo=UTC)
CUTOFF = T0 + timedelta(hours=9)


class Recorder:
    """Stands in for the session; keeps the order of rollback/insert/commit."""

    def __init__(self, fail_insert: bool = False) -> None:
        self.calls: list[str] = []
        self.inserts: list[dict] = []
        self.fail_insert = fail_insert

    def begin_nested(self):
        @asynccontextmanager
        async def savepoint():
            yield

        return savepoint()

    async def execute(self, _statement, params=None):
        if self.fail_insert:
            raise RuntimeError("attempts table missing")
        self.calls.append("insert")
        self.inserts.append(dict(params))

    async def rollback(self):
        self.calls.append("rollback")

    async def commit(self):
        self.calls.append("commit")


def clock():
    ticks = iter(T0 + timedelta(seconds=n) for n in range(100))
    return lambda: next(ticks)


@pytest.mark.asyncio
async def test_failed_build_records_a_failed_attempt_with_reason_and_no_run(
    monkeypatch,
):
    boom = OperationalError("SELECT 1", {}, RuntimeError("connection reset"))
    monkeypatch.setattr(attempts, "build_run", AsyncMock(side_effect=boom))
    db = Recorder()
    with pytest.raises(OperationalError):
        await attempts.build_and_commit(
            db, "kr", CUTOFF, load_policy(), {"kind": "schedule"}, clock=clock()
        )
    # The rollback comes first so the failed row is not discarded with the build.
    assert db.calls == ["rollback", "insert", "commit"]
    (row,) = db.inserts
    assert row["outcome"] == "failed"
    assert row["failure_reason"] == "database_error"
    assert row["exception_class"] == "OperationalError"
    assert row["run_id"] is None
    assert (row["market"], row["trigger_kind"], row["cutoff_at"]) == (
        "kr",
        "schedule",
        CUTOFF,
    )
    assert row["started_at"] < row["finished_at"]


@pytest.mark.asyncio
async def test_stored_attempt_commits_with_the_run(monkeypatch):
    monkeypatch.setattr(attempts, "build_run", AsyncMock(return_value=RUN_ID))
    db = Recorder()
    run_id = await attempts.build_and_commit(
        db, "us", CUTOFF, load_policy(), {"kind": "change", "symbols": 2}, clock=clock()
    )
    assert run_id == RUN_ID
    assert db.calls == ["insert", "commit"]
    (row,) = db.inserts
    assert row["outcome"] == "stored"
    assert row["run_id"] == RUN_ID
    assert row["trigger_kind"] == "change"
    assert row["failure_reason"] is None and row["exception_class"] is None


@pytest.mark.asyncio
async def test_unrecordable_attempt_never_blocks_a_good_run(monkeypatch):
    monkeypatch.setattr(attempts, "build_run", AsyncMock(return_value=RUN_ID))
    db = Recorder(fail_insert=True)
    assert (
        await attempts.build_and_commit(
            db, "kr", CUTOFF, load_policy(), {"kind": "schedule"}
        )
        == RUN_ID
    )
    assert db.calls == ["commit"]


@pytest.mark.asyncio
async def test_unrecordable_failure_still_raises_the_build_error(monkeypatch):
    monkeypatch.setattr(attempts, "build_run", AsyncMock(side_effect=ValueError("x")))
    db = Recorder(fail_insert=True)
    with pytest.raises(ValueError, match="x"):
        await attempts.build_and_commit(
            db, "kr", CUTOFF, load_policy(), {"kind": "schedule"}
        )


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (TimeoutError(), "timeout"),
        (OperationalError("s", {}, RuntimeError()), "database_error"),
        (ValueError("x"), "build_error"),
        (KeyError("x"), "build_error"),
    ],
)
def test_failure_classes_are_closed(error, reason):
    assert attempts.classify_failure(error) == reason
    assert reason in attempts.FAILURE_REASONS


def test_migration_vocabulary_matches_the_code():
    text = (
        Path(__file__).resolve().parents[3]
        / "alembic/versions/20261202_hk8012_scoring_attempts.py"
    ).read_text()
    reasons = re.search(r"failure_reason IN \((.*?)\)", text)
    triggers = re.search(r"trigger_kind IN \((.*?)\)", text)
    assert reasons and triggers
    assert tuple(re.findall(r"'(\w+)'", reasons.group(1))) == attempts.FAILURE_REASONS
    assert tuple(re.findall(r"'(\w+)'", triggers.group(1))) == attempts.TRIGGER_KINDS
    assert "'stored'" in text and "'failed'" in text
    assert attempts.OUTCOMES == ("stored", "failed")


# --- the read block ---------------------------------------------------------


def run_row(*, receipts="recorded", stored_offset=1):
    return {
        "id": RUN_ID,
        "session": "regular",
        "cutoff_at": CUTOFF - timedelta(days=1),
        "stored_at": CUTOFF - timedelta(days=1) + timedelta(minutes=stored_offset),
        "price_basis_at": "2026-12-01T06:30:00+00:00",
        "price_basis_reason": None,
        "has_receipts": receipts != "absent",
        "last_input_received_at": (
            "2026-12-01T06:29:00+00:00" if receipts == "recorded" else None
        ),
    }


def attempt_row(outcome, finished, *, run_id=None):
    failed = outcome == "failed"
    return {
        "id": UUID(int=int(finished.timestamp())),
        "market": "kr",
        "trigger_kind": "schedule",
        "cutoff_at": finished,
        "started_at": finished - timedelta(seconds=5),
        "finished_at": finished,
        "outcome": outcome,
        "failure_reason": "build_error" if failed else None,
        "exception_class": "DataError" if failed else None,
        "run_id": None if failed else run_id,
    }


class StatusDb:
    def __init__(self, run, attempt_rows, *, table=True):
        self.run, self.attempt_rows, self.table = run, attempt_rows, table

    async def scalar(self, _statement, _params=None):
        return self.table

    async def execute(self, statement, params=None):
        if "candidate_scoring_runs" in str(statement):
            row = self.run
        else:
            rows = sorted(
                (
                    r
                    for r in self.attempt_rows
                    if r["market"] == params["market"]
                    and (not params["failed_only"] or r["outcome"] == "failed")
                ),
                key=lambda r: (r["finished_at"], r["id"]),
                reverse=True,
            )
            row = rows[0] if rows else None
        return SimpleNamespace(
            mappings=lambda: SimpleNamespace(one_or_none=lambda: row)
        )


FAILED_AFTER_RUN = [
    attempt_row("stored", CUTOFF - timedelta(days=1), run_id=RUN_ID),
    attempt_row("failed", CUTOFF),
]


@pytest.mark.asyncio
async def test_status_reports_a_failure_newer_than_the_run():
    status = await attempts.read_scoring_status(
        StatusDb(run_row(), FAILED_AFTER_RUN), "kr"
    )
    assert status["latest_run"] == {
        "run_id": str(RUN_ID),
        "session": "regular",
        "cutoff_at": (CUTOFF - timedelta(days=1)).isoformat(),
        "stored_at": (CUTOFF - timedelta(days=1, minutes=-1)).isoformat(),
        "price_basis_at": "2026-12-01T06:30:00+00:00",
        "price_basis_reason": None,
        "last_input_received_at": "2026-12-01T06:29:00+00:00",
        "last_input_received_reason": None,
    }
    assert status["latest_attempt"]["outcome"] == "failed"
    assert status["latest_failed_attempt"] == status["latest_attempt"]
    assert status["latest_failed_attempt"]["failure_reason"] == "build_error"
    assert status["latest_failed_attempt"]["exception_class"] == "DataError"
    assert status["latest_failed_attempt"]["run_id"] is None
    assert status["attempts_reason"] is None


@pytest.mark.asyncio
async def test_a_failure_followed_by_a_stored_run_is_history_not_a_fault():
    rows = [attempt_row("failed", CUTOFF - timedelta(days=2))] + [
        attempt_row("stored", CUTOFF - timedelta(days=1), run_id=RUN_ID)
    ]
    status = await attempts.read_scoring_status(StatusDb(run_row(), rows), "kr")
    assert status["latest_attempt"]["outcome"] == "stored"
    assert status["latest_failed_attempt"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("receipts", "value", "reason"),
    [
        ("recorded", "2026-12-01T06:29:00+00:00", None),
        ("empty_window", None, "no_receipt_in_window"),
        ("absent", None, "not_recorded"),
    ],
)
async def test_input_receipt_time_says_why_it_is_missing(receipts, value, reason):
    status = await attempts.read_scoring_status(
        StatusDb(run_row(receipts=receipts), []), "kr"
    )
    run = status["latest_run"]
    assert (run["last_input_received_at"], run["last_input_received_reason"]) == (
        value,
        reason,
    )
    assert status["latest_attempt"] is None
    assert status["attempts_reason"] == "none_recorded"


@pytest.mark.asyncio
async def test_missing_attempts_table_is_reported_not_raised():
    status = await attempts.read_scoring_status(
        StatusDb(run_row(), [], table=False), "kr"
    )
    assert status["attempts_reason"] == "source_unavailable"
    assert status["latest_attempt"] is None and status["latest_run"] is not None


@pytest.mark.asyncio
async def test_receipt_baseline_records_the_newest_receipt(monkeypatch):
    early, late = T0, T0 + timedelta(minutes=7)

    async def scan(*_args):
        yield (
            "a",
            {},
            [
                {"symbol": "X", "prior_digest": "d1", "last_received_at": early},
                {"symbol": "Y", "prior_digest": "d2", "last_received_at": late},
            ],
        )
        yield "b", {}, [{"symbol": "X", "prior_digest": "d3", "last_received_at": None}]

    monkeypatch.setattr(changes, "scan_receipts", scan)
    monkeypatch.setattr(changes, "tracked_symbols", AsyncMock(return_value={"X", "Y"}))
    state = await changes.receipt_digests(None, "kr", {"X"}, CUTOFF)
    assert state["last_received_at"] == late.isoformat()
    assert state["sources"] == {"a": {"X": "d1", "Y": "d2"}, "b": {"X": "d3"}}
    assert state["tracked"] == ["X", "Y"]

    async def nothing(*_args):
        return
        yield

    monkeypatch.setattr(changes, "scan_receipts", nothing)
    assert (await changes.receipt_digests(None, "kr", set(), CUTOFF))[
        "last_received_at"
    ] is None


# --- HTTP and MCP return the same block -------------------------------------


STORED_RUN = {
    "run_id": str(RUN_ID),
    "market": "kr",
    "venue": "KRX",
    "session": "regular",
    "cutoff_at": (CUTOFF - timedelta(days=1)).isoformat(),
    "buy": [{"symbol": "A", "rank": 1}],
    "sell": [],
}


@pytest.mark.asyncio
async def test_http_and_mcp_return_the_same_run_and_failed_attempt(monkeypatch):
    db = StatusDb(run_row(), FAILED_AFTER_RUN)
    monkeypatch.setattr(settings, "candidate_scoring_enabled", True)
    monkeypatch.setattr(settings, "candidate_scoring_read_token", "fixture")
    read = AsyncMock(return_value=STORED_RUN)
    monkeypatch.setattr(candidate_scoring, "read_run", read)
    monkeypatch.setattr(mcp_tool, "read_run", read)
    monkeypatch.setattr(level_plans, "read_derived_for_run", AsyncMock(return_value=[]))
    monkeypatch.setattr(candidate_scoring, "read_snapshot", lambda _db: nullcontext())

    @asynccontextmanager
    async def mcp_session():
        yield db

    monkeypatch.setattr(mcp_tool, "AsyncSessionLocal", mcp_session)
    app = FastAPI()
    app.include_router(candidate_scoring.router)
    app.add_middleware(AuthMiddleware)

    async def session():
        yield db

    app.dependency_overrides[get_db] = session
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            candidate_scoring.PATH,
            params={"market": "kr", "limit": 5},
            headers={"X-Candidate-Scoring-Read-Token": "fixture"},
        )
    assert response.status_code == 200
    over_http = response.json()
    over_mcp = await mcp_tool.get_candidate_scoring("kr", limit=5)

    normalized_mcp = {
        **over_mcp,
        **{
            board: [
                {
                    key: value
                    for key, value in row.items()
                    if key not in ("level_plan", "level_plan_reason")
                }
                for row in rows
            ]
            for board, rows in over_mcp.items()
            if isinstance(rows, list)
        },
    }
    assert over_http == normalized_mcp
    status = over_http["scoring_status"]
    assert status["latest_run"]["run_id"] == str(RUN_ID)
    assert status["latest_failed_attempt"]["outcome"] == "failed"
    assert status["latest_failed_attempt"]["finished_at"] == CUTOFF.isoformat()
    # The v1 fields are untouched: removing the added key leaves the old payload.
    assert {k: v for k, v in over_http.items() if k != "scoring_status"} == (
        top_candidates(STORED_RUN, 5)
    )
