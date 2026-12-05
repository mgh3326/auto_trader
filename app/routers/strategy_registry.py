"""Strategy registry reads and the board's operator approve/pause (hk 7454, 8221)."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.services.strategy_activity import strategy_activity
from app.services.strategy_registry import (
    DEFAULT_SYMBOL_BUDGET_KRW,
    Market,
    record_strategy_approval,
    strategy_rows,
)

PATH = "/trading/api/strategy-registry/config"
STRATEGIES_PATH = "/trading/api/strategy-registry/strategies"
ACTIVITY_PATH = STRATEGIES_PATH + "/{strategy_id}/activity"
router = APIRouter(tags=["strategy-registry"])


@router.get(PATH)
async def get_runner_config(
    market: Market, db: Annotated[AsyncSession, Depends(get_db)]
) -> dict:
    # One PostgreSQL snapshot for all parts. Convert numeric amounts to
    # strings before JSON decoding so the runner gets exact decimal values.
    # market_budget_krw is the sum of active per-symbol budgets (hk 8499): an
    # informational total, not a cap.
    row = (
        (
            await db.execute(
                text("""
                SELECT
                  (SELECT CAST(COALESCE(SUM(budget_krw), 0) AS text)
                   FROM public.operator_watchlist_current WHERE market = :market) AS market_budget_krw,
                  (SELECT COALESCE(jsonb_agg(to_jsonb(w) ORDER BY w.symbol), '[]'::jsonb)
                   FROM (
                       SELECT symbol, CAST(budget_krw AS text) AS budget_krw, allowed_side,
                              CAST(max_buy_price AS text) AS max_buy_price,
                              CAST(min_sell_price AS text) AS min_sell_price, version
                       FROM public.operator_watchlist_current WHERE market = :market
                   ) w) AS watchlist,
                  (SELECT COALESCE(jsonb_agg(to_jsonb(s) ORDER BY s.strategy_id), '[]'::jsonb)
                   FROM (
                       SELECT strategy_id, code_sha, markets, price_inputs, non_price_inputs,
                              stage, version
                       FROM public.strategy_registry_current
                       WHERE CAST(:market AS text) = ANY (markets)
                         AND stage IN ('live', 'mock_running')
                   ) s) AS strategies
            """),
                {"market": market},
            )
        )
        .mappings()
        .one()
    )
    return {"market": market, **row}


@router.get(STRATEGIES_PATH)
async def list_strategies(
    db: Annotated[AsyncSession, Depends(get_db)], market: Market | None = None
) -> dict:
    # The registry stores no per-strategy amount. market_budget_krw is the
    # active per-symbol budget sum for the requested market: informational, not
    # a cap (hk 8499). Null when no market is requested.
    market_total = None
    if market is not None:
        market_total = (
            await db.execute(
                text("""
                    SELECT CAST(COALESCE(SUM(budget_krw), 0) AS text)
                    FROM public.operator_watchlist_current WHERE market = :market
                """),
                {"market": market},
            )
        ).scalar_one()
    budget = {
        "market_budget_krw": market_total,
        "default_symbol_budget_krw": str(DEFAULT_SYMBOL_BUDGET_KRW),
    }
    rows = await strategy_rows(db, market)
    return {"market": market, "strategies": [{**row, "budget": budget} for row in rows]}


@router.get(ACTIVITY_PATH)
async def get_strategy_activity(
    strategy_id: str,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    rows = await strategy_rows(db, None)
    registry = next((row for row in rows if row["strategy_id"] == strategy_id), None)
    if registry is None:
        raise HTTPException(404, detail="strategy_not_found")
    return await strategy_activity(
        db,
        strategy_id=strategy_id,
        stage=registry["stage"],
        markets=registry["markets"],
        history=registry["history"],
    )


class ApprovalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$", max_length=128)
    code_sha: str = Field(pattern=r"^([0-9a-f]{40}|[0-9a-f]{64})$")
    market: Market


@router.post(STRATEGIES_PATH + "/{strategy_id}/{action}")
async def decide_strategy(
    strategy_id: str,
    action: Literal["approve", "pause"],
    body: ApprovalRequest,
    operator_email: Annotated[str, Header(alias="X-Operator-Email")],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    """AuthMiddleware has already checked the gate, token and operator email."""
    try:
        result = await record_strategy_approval(
            db,
            strategy_id=strategy_id,
            action=action,
            operator_email=operator_email,
            **body.model_dump(),
        )
        if refused := result.get("refused"):
            await db.rollback()
            raise HTTPException(
                404 if refused == "strategy_not_found" else 409, detail=refused
            )
        await db.commit()
    except DBAPIError as exc:
        await db.rollback()
        # at_app holds EXECUTE only after the at_strategy_approver handover.
        if getattr(exc.orig, "sqlstate", None) == "42501":
            raise HTTPException(503, detail="approval_role_not_provisioned") from None
        raise
    return {"strategy_id": strategy_id, "action": action, **result}
