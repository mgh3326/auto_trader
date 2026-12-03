"""hk 7464 — read-only level plans for fillwire.

``GET /trading/api/level-plans?market=kr`` returns the newest stored batch for
one market; ``GET /trading/api/level-plans/v2`` returns it with the v2 fields
(hk 8002, additive). Gate and token live in ``AuthMiddleware``: a disabled surface
answers 404 before any DB access, an unset token is 403 and a wrong token 401.
The router only reads: it imports no order, ledger, approval or broker-mutation
module and never writes (static guard test).
"""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.schemas.level_plans import LevelPlansMissing, LevelPlansResponse
from app.schemas.level_plans_v2 import LevelPlansResponseV2
from app.services.level_plans import service

PlanMarket = Literal["kr", "kr_nxt", "us", "us_day", "upbit", "binance"]

router = APIRouter(prefix="/trading/api/level-plans", tags=["level-plans"])


@router.get("", response_model=LevelPlansResponse | LevelPlansMissing)
async def get_level_plans(
    market: Annotated[PlanMarket, Query(description="plan market")],
    db: Annotated[AsyncSession, Depends(get_db)],
    state: Annotated[str | None, Query(pattern="^(active|watch)$")] = None,
    symbol: Annotated[str | None, Query(max_length=64)] = None,
) -> LevelPlansResponse | LevelPlansMissing:
    payload = await service.read_current(db, market, state=state, symbol=symbol)
    if payload is None:
        return LevelPlansMissing(market=market)
    return LevelPlansResponse(**payload)


@router.get("/v2", response_model=LevelPlansResponseV2 | LevelPlansMissing)
async def get_level_plans_v2(
    market: Annotated[PlanMarket, Query(description="plan market")],
    db: Annotated[AsyncSession, Depends(get_db)],
    state: Annotated[str | None, Query(pattern="^(active|watch)$")] = None,
    symbol: Annotated[str | None, Query(max_length=64)] = None,
) -> LevelPlansResponseV2 | LevelPlansMissing:
    """Contract v2 (hk 8002): the same batch with the v2 fields. v1 is unchanged."""
    payload = await service.read_current_v2(db, market, state=state, symbol=symbol)
    if payload is None:
        return LevelPlansMissing(market=market)
    return LevelPlansResponseV2(**payload)
