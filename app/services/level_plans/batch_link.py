"""hk 9129 — the batch/run link every scoring-based downstream verifies.

A level plan batch made from a scoring run must name that run three ways:
``params.scoring_run_id``, the ``scoring_run_id`` of every plan row, and a row of
``review.candidate_scoring_runs`` for the scoring market the plan market maps to.
A consumer (the order draft generator, E1 issuance) reads these facts in its own
transaction and refuses the batch unless :func:`link_error` returns ``None``.
Plan batches are append-only, so a batch verified once stays what it was even
when another producer stores a newer batch afterwards.

Read-only: one SELECT, no write, no broker or order import.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

#: Plan market -> scoring market. A copy of ``scoring.SCORING_MARKET`` (a test
#: pins them equal) so this check reaches no broker module through ``readers``.
SCORING_MARKET: Final[dict[str, str]] = {
    "kr": "kr",
    "kr_nxt": "kr",
    "us": "us",
    "upbit": "upbit",
}

#: Closed reasons a batch fails its link.
LINK_ERRORS: Final[tuple[str, ...]] = (
    "batch_not_found",
    "batch_market_mismatch",
    "batch_not_live",
    "market_unmapped",
    "batch_unscored",
    "run_id_mismatch",
    "plan_rows_mismatch",
    "run_missing",
    "run_market_mismatch",
)

_FACTS = text(
    """
    SELECT b.id, b.market, b.params ->> 'scoring_run_id' AS batch_run_id,
           b.params ->> 'account' AS account,
           (SELECT count(*) FROM public.level_plans p
             WHERE p.batch_id = b.id
               AND p.scoring_run_id IS DISTINCT FROM
                   CAST(NULLIF(b.params ->> 'scoring_run_id', '') AS uuid)
           ) AS mismatched_rows,
           (SELECT r.market FROM review.candidate_scoring_runs r
             WHERE r.id = CAST(NULLIF(b.params ->> 'scoring_run_id', '') AS uuid)
           ) AS run_market
      FROM public.level_plan_batches b
     WHERE b.id = :batch_id
    """
)


@dataclass(frozen=True, slots=True)
class BatchFacts:
    batch_id: int
    market: str
    batch_run_id: str | None
    account: str | None
    mismatched_rows: int
    run_market: str | None


def _norm(value: Any) -> str | None:
    if value is None:
        return None
    text_value = str(value).strip().lower()
    return text_value or None


def link_error(
    facts: BatchFacts | None,
    *,
    plan_market: str,
    expected_run_id: str | None = None,
    live_only: bool = True,
) -> str | None:
    """Pure: the first reason the batch is not a verified scoring batch, or ``None``."""
    if facts is None:
        return "batch_not_found"
    if facts.market != plan_market:
        return "batch_market_mismatch"
    if live_only and facts.account is not None:
        return "batch_not_live"
    scoring_market = SCORING_MARKET.get(plan_market)
    if scoring_market is None:
        return "market_unmapped"
    run_id = _norm(facts.batch_run_id)
    if run_id is None:
        return "batch_unscored"
    if expected_run_id is not None and run_id != _norm(expected_run_id):
        return "run_id_mismatch"
    if facts.mismatched_rows:
        return "plan_rows_mismatch"
    if facts.run_market is None:
        return "run_missing"
    if facts.run_market != scoring_market:
        return "run_market_mismatch"
    return None


def facts_from_row(row: Mapping[str, Any]) -> BatchFacts:
    return BatchFacts(
        batch_id=int(row["id"]),
        market=row["market"],
        batch_run_id=row["batch_run_id"],
        account=row["account"],
        mismatched_rows=int(row["mismatched_rows"] or 0),
        run_market=row["run_market"],
    )


async def read_facts(db: AsyncSession, batch_id: int) -> BatchFacts | None:
    """The link facts of one stored batch, read in the caller's transaction."""
    row = (await db.execute(_FACTS, {"batch_id": batch_id})).mappings().first()
    return None if row is None else facts_from_row(row)


async def verify(
    db: AsyncSession,
    batch_id: int,
    *,
    plan_market: str,
    expected_run_id: str | None = None,
    live_only: bool = True,
) -> str | None:
    """Read and judge one batch; ``None`` when the link holds."""
    facts = await read_facts(db, batch_id)
    return link_error(
        facts,
        plan_market=plan_market,
        expected_run_id=expected_run_id,
        live_only=live_only,
    )


__all__ = [
    "LINK_ERRORS",
    "BatchFacts",
    "facts_from_row",
    "link_error",
    "read_facts",
    "verify",
]
