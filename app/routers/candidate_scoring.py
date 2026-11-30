"""Token-gated read of stored candidate scoring results."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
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
    RunDetail,
    RunMetadata,
    RunPage,
    SymbolDetail,
)
from app.services.candidate_scoring.policy import Market
from app.services.candidate_scoring.runs import read_run, read_run_page, top_candidates
from app.services.level_plans.service import read_as_of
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
    return top_candidates(run, limit)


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
        return RunPage.model_validate(await read_run_page(db, market, limit, offset))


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


def _project_row(row: dict, side: str) -> BoardRow:
    readiness = row["data_readiness"]
    score_key = "buy_strength" if side == "buy" else "reduce_basis"
    score_reason = row.get("score_unavailable_reason")
    if row[score_key] is None and score_reason is None:
        score_reason = "not_recorded"
    return BoardRow.model_validate(
        {
            **{key: row[key] for key in BoardRow.model_fields if key in row},
            score_key: _exact_score(row[score_key]),
            "score_unavailable_reason": score_reason,
            "reduce_basis_unknown_reason": (
                row.get("reduce_basis_unknown_reason") or score_reason
                if side == "sell"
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
                name: {**factor, "percentile": _exact_score(factor["percentile"])}
                for name, factor in row["factors"].items()
            },
        }
    )


def _detail(run: dict, symbol: str | None = None) -> RunDetail:
    return RunDetail(
        **{key: run[key] for key in RunMetadata.model_fields},
        boards=Boards(
            buy=[
                _project_row(row, "buy")
                for row in run["buy"]
                if symbol is None or row["symbol"] == symbol
            ],
            sell=[
                _project_row(row, "sell")
                for row in run["sell"]
                if symbol is None or row["symbol"] == symbol
            ],
        ),
    )


@router.get(f"{PATH}/runs/{{run_id}}", operation_id="get_candidate_scoring_run")
async def get_run_detail(run_id: UUID, db: Database, response: Response) -> RunDetail:
    async with _snapshot(db, response):
        return _detail(await _load_run(db, None, run_id))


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
        detail = _detail(run, symbol)
        if not (detail.boards.buy or detail.boards.sell):
            raise HTTPException(404, "Symbol not found in candidate scoring run")
        plan = None
        if run["market"] == "binance":
            # Scoring uses USD-M futures; hk 7464 stores Binance spot plans.
            reason = "plan_product_unsupported"
        elif await db.scalar(
            text("""
            SELECT to_regclass('public.level_plans') IS NOT NULL
               AND to_regclass('public.level_plan_batches') IS NOT NULL
        """)
        ):
            plan_market = "kr_nxt" if run["venue"] == "NXT" else run["market"]
            plan = await read_as_of(
                db, plan_market, symbol, datetime.fromisoformat(run["cutoff_at"])
            )
            reason = "no_plan_proven_at_cutoff" if plan is None else None
        else:
            reason = "source_unavailable"
        return SymbolDetail(
            **detail.model_dump(),
            symbol=symbol,
            level_plan=plan,
            level_plan_reason=reason,
        )
