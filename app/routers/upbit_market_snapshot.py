"""On-demand Upbit whole-market snapshot read."""

from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, Response

from app.services.upbit_market_snapshot import get_snapshot

router = APIRouter(prefix="/trading", tags=["market-snapshot"])


@router.get("/api/market-snapshot/upbit")
async def get_upbit_market_snapshot(
    response: Response,
    limit: Annotated[int, Query(ge=1, le=500)] = 20,
    stored_only: bool = False,
    view: Literal["rankings", "rows"] = "rankings",
    sort: Literal["change_rate", "traded_value"] = "change_rate",
    direction: Annotated[Literal["asc", "desc"], Query(alias="dir")] = "desc",
    offset: Annotated[int, Query(ge=0)] = 0,
):
    response.headers["Cache-Control"] = "no-store"
    if view == "rankings" and limit > 100:
        raise HTTPException(status_code=422, detail="limit must be at most 100")
    result = await get_snapshot(
        stored_only=stored_only,
        view=view,
        limit=limit,
        offset=offset,
        sort=sort,
        direction=direction,
    )
    if result is None:
        raise HTTPException(status_code=404, detail="저장된 업비트 스냅샷이 없습니다.")
    return result
