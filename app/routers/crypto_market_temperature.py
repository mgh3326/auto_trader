"""Read and on-demand build for Upbit KRW market temperature."""

from datetime import UTC, datetime, timedelta
from datetime import date as Date
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.services.crypto_market_temperature import (
    build_snapshot,
    insert_snapshot,
    read_snapshot,
    read_snapshots,
)

router = APIRouter(tags=["crypto-market-temperature"])


class RunRequest(BaseModel):
    run: bool
    date: Date | None = None


@router.get("/trading/api/crypto-market-temperature")
async def get_crypto_market_temperature(
    db: Annotated[AsyncSession, Depends(get_db)],
    start: Annotated[Date, Query(alias="from")],
    end: Annotated[Date, Query(alias="to")],
) -> dict[str, Any]:
    if start > end:
        raise HTTPException(status_code=422, detail="invalid_date_range")
    return {
        "schema_version": "crypto-market-temperature/v1",
        "sessions": await read_snapshots(db, start, end),
    }


@router.post("/trading/api/crypto-market-temperature")
async def run_crypto_market_temperature(
    request: RunRequest, db: Annotated[AsyncSession, Depends(get_db)]
) -> dict[str, Any]:
    if not request.run:
        raise HTTPException(status_code=422, detail="run_required")
    today = datetime.now(UTC).date()
    day = request.date or today - timedelta(days=1)
    if day >= today:
        raise HTTPException(status_code=422, detail="not_settled_utc_day")
    snapshot = await build_snapshot(db, day)
    if snapshot is None:
        raise HTTPException(status_code=409, detail="collection_incomplete")
    inserted = await insert_snapshot(db, snapshot)
    await db.commit()
    if inserted:
        return {"status": "committed", **snapshot}
    stored = await read_snapshot(db, day)
    if stored is None:
        return {
            "status": "already_recorded",
            "session_date": day.isoformat(),
            "definition_version": snapshot["definition_version"],
        }
    return {"status": "already_recorded", "snapshot": stored}
