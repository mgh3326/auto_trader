"""DEFAULT-profile read of stored candidate rankings."""

from typing import Annotated, Any
from uuid import UUID

from pydantic import Field

from app.core.config import settings
from app.core.db import AsyncSessionLocal
from app.services.candidate_scoring.attempts import candidates_with_status
from app.services.candidate_scoring.policy import Market
from app.services.candidate_scoring.runs import read_run


async def get_candidate_scoring(
    market: Market,
    run_id: UUID | None = None,
    limit: Annotated[int, Field(ge=1, le=100)] = 10,
) -> dict[str, Any]:
    """Read ranked boards and factors from a saved scoring run.

    Boards: buy, sell (reduce confirmed non-parking holdings), cash_raising
    (parking holdings as funding for ranked buys), futures_close and
    futures_short (the USD-M futures market). board_states explains held or empty boards.

    scoring_status says how fresh the market's board is: its latest stored run
    (session, cutoff, price_basis_at, last_input_received_at) and the latest
    build attempt, including a failure newer than that run.
    """
    if not settings.candidate_scoring_enabled:
        return {"error_code": "candidate_scoring_disabled"}
    async with AsyncSessionLocal() as db:
        run = await read_run(db, market, run_id)
        if run is None:
            return {"error_code": "candidate_scoring_run_not_found"}
        return await candidates_with_status(db, market, run, limit)


def register_candidate_scoring(mcp: Any) -> None:
    mcp.tool()(get_candidate_scoring)
