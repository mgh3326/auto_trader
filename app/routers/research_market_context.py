"""Point-in-time market context, stored first and fetched once when missing (hk 8849)."""

from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query

from app.schemas.research_market_context import MarketContext
from app.services.market_context.service import AsOfInFuture, read_market_context

router = APIRouter(prefix="/trading", tags=["research-minutes-market-context"])


@router.get("/api/research-minutes/market-context")
async def get_market_context(
    market: Literal["kr", "crypto"],
    symbol: Annotated[str, Query(min_length=1, max_length=20)],
    as_of: Annotated[datetime | None, Query()] = None,
) -> MarketContext:
    # Authentication is enforced by the existing research-minutes machine-token middleware.
    if not symbol.strip():
        raise HTTPException(status_code=422, detail="symbol must not be blank")
    if as_of is not None and as_of.tzinfo is None:
        raise HTTPException(status_code=422, detail="as_of must be timezone-aware")
    try:
        return await read_market_context(market, symbol, as_of)
    except AsOfInFuture as exc:
        raise HTTPException(status_code=422, detail="as_of is in the future") from exc
