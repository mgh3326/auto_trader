"""Technical rating snapshots behind the candidate-scoring read gate."""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.core.symbol import to_db_symbol
from app.services.market_events.session_calendar import Market
from app.services.technical_rating import DEFINITION_VERSION
from app.services.technical_rating_store import read_session

router = APIRouter(tags=["technical-rating"])


@router.get("/trading/api/technical-rating")
async def get_technical_rating(
    db: Annotated[AsyncSession, Depends(get_db)],
    market: Market,
    day: Annotated[date, Query(alias="date")],
    symbol: Annotated[str | None, Query(min_length=1, max_length=32)] = None,
) -> dict[str, object]:
    return {
        "schema_version": DEFINITION_VERSION,
        "ratings": await read_session(
            db, market, day, to_db_symbol(symbol) if symbol else None
        ),
    }
