"""Read-only KR market temperature behind the candidate-scoring token gate."""

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.services.kr_market_temperature import read_snapshots

router = APIRouter(tags=["kr-market-temperature"])


@router.get("/trading/api/kr-market-temperature")
async def get_kr_market_temperature(
    db: Annotated[AsyncSession, Depends(get_db)],
    start: Annotated[date, Query(alias="from")],
    end: Annotated[date, Query(alias="to")],
) -> dict[str, object]:
    if start > end:
        raise HTTPException(status_code=422, detail="invalid_date_range")
    return {
        "schema_version": "kr-market-temperature/v1",
        "sessions": await read_snapshots(db, start, end),
    }
