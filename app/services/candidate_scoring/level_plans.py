"""Attach run-derived level plans to the board rows that produced them."""

from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.candidate_scoring.policy import LEVEL_PLAN_UNSUPPORTED_MARKETS
from app.services.level_plans.service import read_derived_for_run

_LEVEL_PLAN_TABLES = text("""
    SELECT to_regclass('public.level_plans') IS NOT NULL
       AND to_regclass('public.level_plan_batches') IS NOT NULL
""")

# The plan side a board row takes, or None when no plan producer exists.
_BOARD_SIDE: dict[str, str | None] = {
    "buy": "buy",
    "sell": "reduce",
    "cash_raising": None,
    "futures_close": None,
    "futures_short": None,
}

PlanContext = tuple[str | None, str | None]
AttachedPlans = dict[str, list[tuple[dict[str, Any] | None, str | None]]]


async def plan_context_for_run(db: AsyncSession, run: Mapping[str, Any]) -> PlanContext:
    """Return the plan market and any closed reason plans cannot be read."""
    if run["market"] in LEVEL_PLAN_UNSUPPORTED_MARKETS:
        return None, "plan_product_unsupported"
    if not await db.scalar(_LEVEL_PLAN_TABLES):
        return None, "source_unavailable"
    return ("kr_nxt" if run["venue"] == "NXT" else run["market"]), None


def _plan_for_row(
    board: str,
    row: Mapping[str, Any],
    plans: Mapping[str, list[dict[str, Any]]],
    unavailable: str | None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Select the newest plan matching this board, symbol, and row kind."""
    if unavailable is not None:
        return None, unavailable
    side = _BOARD_SIDE[board]
    if side is None:
        return None, "not_applicable_board"
    candidates = [plan for plan in plans.get(row["symbol"], []) if plan["side"] == side]
    if not candidates:
        return None, "no_reduce_plan" if side == "reduce" else "no_plan_for_run"
    for plan in candidates:
        if _plan_belongs_to_row(plan, board, row.get("row_kind")):
            return plan, None
    # Plans exist for the symbol but none was built from this (board, row kind).
    return None, "no_plan_for_row"


def _plan_belongs_to_row(
    plan: Mapping[str, Any], board: str, row_kind: str | None
) -> bool:
    """True when the plan was built from this board row (hk 8594).

    The plan records the board and buy row kind it came from. A plan with no
    recorded board matches by side only; a plan with no recorded row kind is a
    new-entry plan. A row without a kind (an old run, or the sell board) cannot
    tell kinds apart, so it takes any plan of its side.
    """
    plan_board = plan.get("scoring_board")
    if plan_board is not None and plan_board != board:
        return False
    if row_kind is None:
        return True
    return (plan.get("scoring_row_kind") or "new_entry") == row_kind


async def attach_derived_plans(
    db: AsyncSession,
    run: Mapping[str, Any],
    boards: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    context: PlanContext | None = None,
) -> tuple[PlanContext, AttachedPlans]:
    """Read a run's plans and choose one per board row using the HTTP rule.

    The return value preserves board and row order; each row maps to its full
    derived plan and the reason when no plan applies.
    """
    context = context if context is not None else await plan_context_for_run(db, run)
    plan_market, unavailable = context
    plans_by_symbol: dict[str, list[dict[str, Any]]] = {}
    symbols = sorted({row["symbol"] for rows in boards.values() for row in rows})
    if plan_market is not None:
        for plan in await read_derived_for_run(
            db, plan_market, str(run["run_id"]), symbols
        ):
            plans_by_symbol.setdefault(plan["symbol"], []).append(plan)
    return context, {
        board: [_plan_for_row(board, row, plans_by_symbol, unavailable) for row in rows]
        for board, rows in boards.items()
    }
