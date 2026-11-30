"""DEFAULT-profile read of stored candidate rankings."""

from typing import Annotated, Any
from uuid import UUID

from pydantic import Field

from app.core.config import settings
from app.core.db import AsyncSessionLocal
from app.services.candidate_scoring.policy import Market
from app.services.candidate_scoring.runs import read_run, top_candidates


async def get_candidate_scoring(
    market: Market,
    run_id: UUID | None = None,
    limit: Annotated[int, Field(ge=1, le=100)] = 10,
) -> dict[str, Any]:
    """Read ranked BUY and SELL candidates and factors from a saved scoring run."""
    if not settings.candidate_scoring_enabled:
        return {"error_code": "candidate_scoring_disabled"}
    async with AsyncSessionLocal() as db:
        run = await read_run(db, market, run_id)
    if run is None:
        return {"error_code": "candidate_scoring_run_not_found"}
    return top_candidates(run, limit)


def register_candidate_scoring(mcp: Any) -> None:
    mcp.tool()(get_candidate_scoring)
