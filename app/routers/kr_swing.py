"""``GET /trading/api/kr-swing/signals`` — read-only (hk 8231).

The candidate-scoring read gate in ``AuthMiddleware`` guards this path: the
default-off ``CANDIDATE_SCORING_ENABLED`` flag, then the read token header.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.services.kr_swing.reader import read_signals

router = APIRouter(tags=["kr-swing"])
Database = Annotated[AsyncSession, Depends(get_db)]


@router.get("/trading/api/kr-swing/signals")
async def get_kr_swing_signals(
    db: Database,
    session_date: Annotated[date, Query(alias="date")],
) -> dict[str, object]:
    signals = await read_signals(db, session_date)
    return {
        "schema_version": "kr-swing-signals/v1",
        "session_date": session_date.isoformat(),
        "signals": signals,
    }
