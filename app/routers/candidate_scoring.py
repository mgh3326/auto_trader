"""Token-gated read of stored candidate scoring results."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime
from decimal import Decimal, localcontext
from fractions import Fraction
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Response
from sqlalchemy import text
from sqlalchemy.exc import TimeoutError as PoolTimeoutError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.schemas.candidate_scoring import (
    BoardRow,
    Boards,
    BoardStates,
    RunDetail,
    RunMetadata,
    RunPage,
    SymbolDetail,
)
from app.services.candidate_outcomes.models import CandidateReport
from app.services.candidate_outcomes.report import read_candidate_report
from app.services.candidate_scoring.attempts import (
    candidates_with_status,
    read_scoring_status,
)
from app.services.candidate_scoring.policy import LEVEL_PLAN_UNSUPPORTED_MARKETS, Market
from app.services.candidate_scoring.ranking import BOARDS
from app.services.candidate_scoring.runs import (
    REDUCE_BOARDS,
    SCORE_FIELDS,
    read_names,
    read_run,
    read_run_page,
)
from app.services.level_plans.outcomes import (
    DEFAULT_PAGE_SIZE,
    MAX_PAGE_SIZE,
    OutcomeCohortTooLarge,
    OutcomeMarket,
)
from app.services.level_plans.service import read_as_of, read_derived_for_run
from app.services.retro_v1.envelope import RetroReadError, read_snapshot

PATH = "/trading/api/candidate-scoring"
router = APIRouter(tags=["candidate-scoring"])
Database = Annotated[AsyncSession, Depends(get_db)]


@asynccontextmanager
async def _snapshot(db: AsyncSession, response: Response) -> AsyncIterator[None]:
    response.headers["Cache-Control"] = "no-store"
    try:
        async with read_snapshot(db):
            yield
    except (RetroReadError, PoolTimeoutError):
        raise HTTPException(503, "Candidate scoring storage unavailable") from None


@router.get(PATH)
async def get_candidate_scoring(
    market: Market,
    db: Database,
    response: Response,
    run_id: UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 10,
) -> dict:
    async with _snapshot(db, response):
        run = await _load_run(db, market, run_id)
        return await candidates_with_status(db, market, run, limit)


@router.get(f"{PATH}/plan-outcomes", operation_id="get_level_plan_outcomes")
async def get_plan_outcomes(
    market: OutcomeMarket,
    db: Database,
    response: Response,
    start_date: Annotated[date | None, Query(alias="from")] = None,
    end_date: Annotated[date | None, Query(alias="to")] = None,
    run_id: UUID | None = None,
    batch_id: Annotated[int | None, Query(ge=1, le=9_223_372_036_854_775_807)] = None,
    evaluated_at: datetime | None = None,
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
    offset: Annotated[int, Query(ge=0, le=2_147_483_647)] = 0,
    candidate_offset: Annotated[int, Query(ge=0, le=2_147_483_647)] = 0,
) -> CandidateReport:
    if start_date is not None and end_date is not None and start_date > end_date:
        raise HTTPException(422, "from must be on or before to")
    if batch_id is not None and evaluated_at is None:
        raise HTTPException(422, "batch_id needs evaluated_at")
    if evaluated_at is not None and (
        evaluated_at.tzinfo is None or evaluated_at > datetime.now(UTC)
    ):
        raise HTTPException(422, "evaluated_at must be a past instant with a timezone")
    response.headers["Cache-Control"] = "no-store"
    try:
        return await read_candidate_report(
            db,
            market,
            start_date=start_date,
            end_date=end_date,
            run_id=run_id,
            batch_id=batch_id,
            evaluated_at=evaluated_at,
            limit=limit,
            offset=offset,
            candidate_offset=candidate_offset,
        )
    except OutcomeCohortTooLarge as exc:
        raise HTTPException(422, str(exc)) from None
    except (RetroReadError, PoolTimeoutError):
        raise HTTPException(503, "Candidate scoring storage unavailable") from None


async def _load_run(
    db: AsyncSession, market: Market | None, run_id: UUID | None
) -> dict:
    run = await read_run(db, market, run_id)
    if run is None:
        raise HTTPException(404, "Candidate scoring run not found")
    return run


@router.get(f"{PATH}/runs", operation_id="list_candidate_scoring_runs")
async def get_run_page(
    market: Market,
    db: Database,
    response: Response,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0, le=2_147_483_647)] = 0,
) -> RunPage:
    async with _snapshot(db, response):
        page = await read_run_page(db, market, limit, offset)
        return RunPage.model_validate(
            {**page, "scoring_status": await read_scoring_status(db, market)}
        )


def _exact_score(value: str | None) -> str | None:
    if value is None or "/" not in value:
        return value
    ratio = Fraction(value)
    divisor = ratio.denominator
    for prime in (2, 5):
        while divisor % prime == 0:
            divisor //= prime
    if divisor != 1:
        return value
    with localcontext() as context:
        context.prec = len(str(abs(ratio.numerator))) + ratio.denominator.bit_length()
        return format(Decimal(ratio.numerator) / Decimal(ratio.denominator), "f")


_LEVEL_PLAN_TABLES = text("""
    SELECT to_regclass('public.level_plans') IS NOT NULL
       AND to_regclass('public.level_plan_batches') IS NOT NULL
""")


async def _plan_context(db: AsyncSession, run: dict) -> tuple[str | None, str | None]:
    """(plan market, closed unavailable reason) for one run.

    ``None`` for the market means no plan is read; the reason then explains it
    and is the reason both the point-in-time and the derived fields report.
    """
    if run["market"] in LEVEL_PLAN_UNSUPPORTED_MARKETS:
        return None, "plan_product_unsupported"
    if not await db.scalar(_LEVEL_PLAN_TABLES):
        return None, "source_unavailable"
    return ("kr_nxt" if run["venue"] == "NXT" else run["market"]), None


def _project_row(
    row: dict,
    board: str,
    name: str | None,
    validation: dict[str, dict] | None = None,
    derived: dict | None = None,
    derived_reason: str | None = None,
) -> BoardRow:
    readiness = row["data_readiness"]
    score_key = SCORE_FIELDS[board]
    score_reason = row.get("score_unavailable_reason")
    if row.get(score_key) is None and score_reason is None:
        score_reason = "not_recorded"
    validation = validation or {}
    return BoardRow.model_validate(
        {
            **{key: row[key] for key in BoardRow.model_fields if key in row},
            "name": name,
            "name_reason": "name_unknown" if name is None else None,
            "derived_level_plan": derived,
            "derived_level_plan_reason": None
            if derived is not None
            else derived_reason,
            score_key: _exact_score(row.get(score_key)),
            "score_unavailable_reason": score_reason,
            "reduce_basis_unknown_reason": (
                row.get("reduce_basis_unknown_reason") or score_reason
                if board in REDUCE_BOARDS
                else None
            ),
            "data_readiness": str(readiness) if readiness is not None else None,
            "data_readiness_unknown_reason": "not_recorded"
            if readiness is None
            else None,
            "pending_news_unknown_reason": "not_recorded"
            if row["pending_news"] is None
            else None,
            "factors": {
                name: {
                    **factor,
                    "percentile": _exact_score(factor["percentile"]),
                    "usage_reason": "not_recorded"
                    if factor.get("usage") is None
                    else None,
                    "validation_state": (validation.get(name) or {}).get(
                        "validation_state"
                    ),
                }
                for name, factor in row["factors"].items()
            },
        }
    )


#: The plan side a board row takes, or ``None`` when no plan producer exists for
#: that board (hk 8541). A sell row takes a reduce plan or none — never the buy
#: plan of the same symbol.
_BOARD_SIDE: dict[str, str | None] = {
    "buy": "buy",
    "sell": "reduce",
    "cash_raising": None,
    "futures_close": None,
    "futures_short": None,
}


def _derived_plan_for_row(
    board: str, row: dict, plans: dict[str, list[dict]], unavailable: str | None
) -> tuple[dict | None, str | None]:
    """The derived plan for one board row, or why it has none (hk 8541).

    ``plans`` holds the run's plans newest first per symbol. A buy row takes the
    newest buy-side plan built from a row of the same ``row_kind`` (hk 8079; a
    plan or a run stored before that key carries none, which matches any row). A
    sell row takes the reduce plan of the symbol (hk 8024) and never the buy plan.
    """
    if unavailable is not None:
        return None, unavailable
    side = _BOARD_SIDE[board]
    if side is None:
        return None, "not_applicable_board"
    candidates = [plan for plan in plans.get(row["symbol"], []) if plan["side"] == side]
    if not candidates:
        return None, "no_reduce_plan" if side == "reduce" else "no_plan_for_run"
    row_kind = row.get("row_kind")
    if row_kind is None:
        return candidates[0], None
    for plan in candidates:
        if plan["row_kind"] in (None, row_kind):
            return plan, None
    return None, "row_kind_mismatch"


async def _detail(
    db: AsyncSession,
    run: dict,
    symbol: str | None = None,
    *,
    context: tuple[str | None, str | None] | None = None,
) -> RunDetail:
    selected = {
        board: [row for row in run[board] if symbol is None or row["symbol"] == symbol]
        for board in BOARDS
        if run.get(board) is not None
    }
    names = await read_names(
        db, run["market"], {row["symbol"] for rows in selected.values() for row in rows}
    )
    # A board key absent from an older stored run projects as null, not empty.
    validation = run.get("factor_validation") or {}
    plan_market, unavailable = context or await _plan_context(db, run)
    derived: dict[str, list[dict]] = {}
    if plan_market is not None:
        for plan in await read_derived_for_run(
            db,
            plan_market,
            run["run_id"],
            sorted({row["symbol"] for rows in selected.values() for row in rows}),
        ):
            derived.setdefault(plan["symbol"], []).append(plan)
    boards = {
        board: [
            _project_row(
                row,
                board,
                names.get(row["symbol"]),
                validation,
                *_derived_plan_for_row(board, row, derived, unavailable),
            )
            for row in rows
        ]
        for board, rows in selected.items()
    }
    states = run.get("board_states")
    return RunDetail(
        **{
            key: run[key]
            for key in RunMetadata.model_fields
            if key in run and key != "price_basis_reason"
        },
        price_basis_reason=run.get("price_basis_reason")
        or ("not_recorded" if run.get("price_basis_at") is None else None),
        boards=Boards(**boards),
        add_on_comparison=run.get("add_on_comparison"),
        board_states=BoardStates.model_validate(states) if states else None,
    )


@router.get(f"{PATH}/runs/{{run_id}}", operation_id="get_candidate_scoring_run")
async def get_run_detail(run_id: UUID, db: Database, response: Response) -> RunDetail:
    async with _snapshot(db, response):
        return await _detail(db, await _load_run(db, None, run_id))


@router.get(
    f"{PATH}/runs/{{run_id}}/symbols/{{symbol}}",
    operation_id="get_candidate_scoring_symbol",
)
async def get_symbol_detail(
    run_id: UUID,
    symbol: Annotated[str, Path(min_length=1, max_length=64)],
    db: Database,
    response: Response,
) -> SymbolDetail:
    async with _snapshot(db, response):
        run = await _load_run(db, None, run_id)
        context = await _plan_context(db, run)
        detail = await _detail(db, run, symbol, context=context)
        if not any(getattr(detail.boards, board) for board in BOARDS):
            raise HTTPException(404, "Symbol not found in candidate scoring run")
        plan_market, unavailable = context
        plan = (
            None
            if plan_market is None
            else await read_as_of(
                db, plan_market, symbol, datetime.fromisoformat(run["cutoff_at"])
            )
        )
        if unavailable is not None:
            reason = unavailable
        elif plan is None:
            reason = "no_plan_proven_at_cutoff"
        else:
            reason = None
        name = next(
            row.name for board in BOARDS for row in getattr(detail.boards, board) or []
        )
        return SymbolDetail(
            **detail.model_dump(),
            symbol=symbol,
            name=name,
            name_reason="name_unknown" if name is None else None,
            level_plan=plan,
            level_plan_reason=reason,
        )
