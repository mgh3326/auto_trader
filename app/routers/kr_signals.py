"""``GET /trading/api/kr-signals`` — read-only (hk 8600).

The candidate-scoring read gate in ``AuthMiddleware`` guards this path: the
default-off ``CANDIDATE_SCORING_ENABLED`` flag, then the read token header. The
gate answers before any database access.
"""

from __future__ import annotations

from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.services.kr_signals.definitions import STAGES
from app.services.kr_signals.reader import read_signals

router = APIRouter(tags=["kr-signals"])
Database = Annotated[AsyncSession, Depends(get_db)]

_ALL_STAGES = frozenset(stage for stages in STAGES.values() for stage in stages)


@router.get("/trading/api/kr-signals")
async def get_kr_signals(
    db: Database,
    session_date: Annotated[date, Query(alias="date")],
    signal: Literal["high52", "vol", "rs"] | None = None,
    stage: str | None = None,
    market: Literal["kr", "coin"] = "kr",
    basis: Literal["confirmed", "provisional"] = "confirmed",
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
    version: Annotated[str | None, Query(pattern=r"^v[0-9]+$")] = None,
) -> dict[str, object]:
    if stage is not None and stage not in _ALL_STAGES:
        raise HTTPException(status_code=422, detail="unknown stage")
    if market == "coin" and basis == "provisional":
        raise HTTPException(422, "coin signals require confirmed basis")
    await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    body = await read_signals(
        db,
        session_date,
        signal=signal,
        stage=stage,
        limit=limit,
        offset=offset,
        version=version,
        basis=basis,
        **({"market": "coin"} if market == "coin" else {}),
    )
    return {
        "schema_version": f"{market}-signals/v1",
        "session_date": session_date.isoformat(),
        **body,
    }
