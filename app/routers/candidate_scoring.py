"""Token-gated read of stored candidate scoring results."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.services.candidate_scoring.policy import Market
from app.services.candidate_scoring.runs import read_run, top_candidates

PATH = "/trading/api/candidate-scoring"
router = APIRouter(tags=["candidate-scoring"])


@router.get(PATH)
async def get_candidate_scoring(
    market: Market,
    db: Annotated[AsyncSession, Depends(get_db)],
    run_id: UUID | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 10,
) -> dict:
    run = await read_run(db, market, run_id)
    if run is None:
        raise HTTPException(404, "Candidate scoring run not found")
    return top_candidates(run, limit)
