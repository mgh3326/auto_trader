"""Append-only record of every scoring build attempt and its read projection.

A stored run is the only trace a *successful* build leaves. A failed build rolls
back and leaves nothing, so the board kept showing the previous run with no hint
that newer builds were failing (2026-12-02 07:52 KST, hk 8010). Each attempt now
writes one ``review.candidate_scoring_attempts`` row: ``stored`` in the run's own
transaction, ``failed`` in a fresh one after the rollback.

The record is evidence, not authority. Writing it never blocks or undoes a run:
a missing table or a failed insert is logged and the build carries on.
"""

import logging
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.candidate_scoring.build import build_run
from app.services.candidate_scoring.policy import Market, Policy
from app.services.candidate_scoring.runs import top_candidates

logger = logging.getLogger(__name__)

Outcome = Literal["stored", "failed"]
# Closed vocabularies. The migration repeats both as CHECK literals and a test
# pins the two lists together.
OUTCOMES: tuple[Outcome, ...] = ("stored", "failed")
TRIGGER_KINDS = ("schedule", "change")
FAILURE_REASONS = ("database_error", "timeout", "build_error")

_RECEIPT_FIELD = "_receipt_digests"
_TABLE = "review.candidate_scoring_attempts"
_INSERT = text(f"""
    INSERT INTO {_TABLE} (id, market, trigger_kind, cutoff_at, started_at,
                          finished_at, outcome, failure_reason, exception_class, run_id)
    VALUES (:id, :market, :trigger_kind, :cutoff_at, :started_at,
            :finished_at, :outcome, :failure_reason, :exception_class, :run_id)
""")
_ATTEMPT_COLUMNS = """
    id, market, trigger_kind, cutoff_at, started_at, finished_at, outcome,
    failure_reason, exception_class, run_id
"""


def classify_failure(exc: BaseException) -> str:
    """Map an exception to a closed reason; the class name is stored separately."""
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, SQLAlchemyError):
        return "database_error"
    return "build_error"


def _now() -> datetime:
    return datetime.now(UTC)


def _trigger_kind(trigger: Mapping[str, Any]) -> str:
    kind = trigger.get("kind")
    return kind if kind in TRIGGER_KINDS else "schedule"


async def _insert(
    db: AsyncSession,
    market: Market,
    trigger_kind: str,
    cutoff: datetime,
    started_at: datetime,
    outcome: Outcome,
    *,
    run_id: UUID | None = None,
    exc: BaseException | None = None,
    clock: Callable[[], datetime] = _now,
) -> None:
    """Write one attempt row inside a savepoint; never raise."""
    params = {
        "id": uuid4(),
        "market": market,
        "trigger_kind": trigger_kind,
        "cutoff_at": cutoff,
        "started_at": started_at,
        # The wall clock can step back; the table requires finished >= started.
        "finished_at": max(started_at, clock()),
        "outcome": outcome,
        "failure_reason": classify_failure(exc) if exc is not None else None,
        "exception_class": type(exc).__name__[:100] if exc is not None else None,
        "run_id": run_id,
    }
    try:
        async with db.begin_nested():
            await db.execute(_INSERT, params)
    except Exception as write_error:
        logger.warning(
            "candidate scoring attempt not recorded market=%s outcome=%s error=%s",
            market,
            outcome,
            type(write_error).__name__,
        )


async def build_and_commit(
    db: AsyncSession,
    market: Market,
    cutoff: datetime,
    policy: Policy,
    trigger: Mapping[str, Any],
    *,
    clock: Callable[[], datetime] = _now,
) -> UUID:
    """Build, record the attempt and commit; on failure record it and re-raise.

    The caller keeps ownership of the snapshot pin and of anything after the
    commit (such as the stream notification).
    """
    started_at = clock()
    kind = _trigger_kind(trigger)
    try:
        run_id = await build_run(db, market, cutoff, policy, trigger)
        await _insert(
            db, market, kind, cutoff, started_at, "stored", run_id=run_id, clock=clock
        )
        await db.commit()
        return run_id
    except Exception as exc:
        try:
            await db.rollback()
            await _insert(
                db, market, kind, cutoff, started_at, "failed", exc=exc, clock=clock
            )
            await db.commit()
        except Exception as record_error:
            logger.warning(
                "candidate scoring failed attempt not committed market=%s error=%s",
                market,
                type(record_error).__name__,
            )
        raise


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _attempt(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "attempt_id": str(row["id"]),
        "market": row["market"],
        "trigger_kind": row["trigger_kind"],
        "cutoff_at": _iso(row["cutoff_at"]),
        "started_at": _iso(row["started_at"]),
        "finished_at": _iso(row["finished_at"]),
        "outcome": row["outcome"],
        "failure_reason": row["failure_reason"],
        "exception_class": row["exception_class"],
        "run_id": str(row["run_id"]) if row["run_id"] is not None else None,
    }


async def _latest_run(db: AsyncSession, market: Market) -> dict[str, Any] | None:
    row = (
        (
            await db.execute(
                text(f"""
                SELECT id, session, cutoff_at, stored_at,
                       payload->>'price_basis_at' AS price_basis_at,
                       payload->>'price_basis_reason' AS price_basis_reason,
                       payload->'{_RECEIPT_FIELD}' IS NOT NULL AS has_receipts,
                       payload->'{_RECEIPT_FIELD}'->>'last_received_at'
                           AS last_input_received_at
                FROM review.candidate_scoring_runs
                WHERE market = :market
                ORDER BY cutoff_at DESC, stored_at DESC, id DESC LIMIT 1
            """),
                {"market": market},
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        return None
    if row["last_input_received_at"] is not None:
        receipt_reason = None
    elif row["has_receipts"]:
        receipt_reason = "no_receipt_in_window"
    else:
        receipt_reason = "not_recorded"
    return {
        "run_id": str(row["id"]),
        "session": row["session"],
        "cutoff_at": _iso(row["cutoff_at"]),
        "stored_at": _iso(row["stored_at"]),
        "price_basis_at": row["price_basis_at"],
        "price_basis_reason": row["price_basis_reason"]
        or ("not_recorded" if row["price_basis_at"] is None else None),
        "last_input_received_at": row["last_input_received_at"],
        "last_input_received_reason": receipt_reason,
    }


async def _latest_attempt(
    db: AsyncSession, market: Market, *, failed_only: bool
) -> Mapping[str, Any] | None:
    return (
        (
            await db.execute(
                text(f"""
                SELECT {_ATTEMPT_COLUMNS} FROM {_TABLE}
                WHERE market = :market
                  AND (NOT :failed_only OR outcome = 'failed')
                ORDER BY finished_at DESC, id DESC LIMIT 1
            """),
                {"market": market, "failed_only": failed_only},
            )
        )
        .mappings()
        .one_or_none()
    )


async def read_scoring_status(db: AsyncSession, market: Market) -> dict[str, Any]:
    """The market's freshness block, identical on the HTTP read and the MCP tool.

    ``latest_failed_attempt`` is set only while a failure is unresolved: the
    latest failed attempt finished after the latest run was stored (or no run
    exists). A failure followed by a stored run is history, not a current fault.
    ``attempts_reason`` explains a null ``latest_attempt``.
    """
    latest_run = await _latest_run(db, market)
    attempts_reason: str | None = None
    latest_attempt: dict[str, Any] | None = None
    latest_failed: dict[str, Any] | None = None
    if not await db.scalar(text(f"SELECT to_regclass('{_TABLE}') IS NOT NULL")):
        attempts_reason = "source_unavailable"
    else:
        latest = await _latest_attempt(db, market, failed_only=False)
        if latest is None:
            attempts_reason = "none_recorded"
        else:
            latest_attempt = _attempt(latest)
            failed = (
                latest
                if latest["outcome"] == "failed"
                else await _latest_attempt(db, market, failed_only=True)
            )
            if failed is not None and (
                latest_run is None
                or failed["finished_at"]
                > datetime.fromisoformat(latest_run["stored_at"])
            ):
                latest_failed = _attempt(failed)
    return {
        "market": market,
        "latest_run": latest_run,
        "latest_attempt": latest_attempt,
        "latest_failed_attempt": latest_failed,
        "attempts_reason": attempts_reason,
    }


async def candidates_with_status(
    db: AsyncSession, market: Market, run: dict[str, Any], limit: int
) -> dict[str, Any]:
    """``top_candidates`` plus the market's ``scoring_status`` block.

    The one projection both the HTTP read and the MCP tool return, so the two
    cannot drift. The block describes the market's latest state even when an
    older ``run_id`` was requested.
    """
    return {
        **top_candidates(run, limit),
        "scoring_status": await read_scoring_status(db, market),
    }
