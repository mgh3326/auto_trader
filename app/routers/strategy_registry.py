"""Read-only configuration for the external strategy runner."""

from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.services.strategy_registry import MARKET_BUDGET_KRW, Market

PATH = "/trading/api/strategy-registry/config"
router = APIRouter(tags=["strategy-registry"])


@router.get(PATH)
async def get_runner_config(
    market: Market, db: Annotated[AsyncSession, Depends(get_db)]
) -> dict:
    # One PostgreSQL snapshot for both parts. Convert numeric amounts to
    # strings before JSON decoding so the runner gets exact decimal values.
    row = (
        (
            await db.execute(
                text("""
                SELECT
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
    return {"market": market, "market_budget_krw": str(MARKET_BUDGET_KRW), **row}
