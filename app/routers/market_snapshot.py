"""On-demand KR whole-market data, gated by the research-minutes token."""

from typing import Annotated, Any, Literal

from fastapi import APIRouter, HTTPException, Query, Response

from app.services.kr_market_daily.snapshot import get_snapshot, get_snapshot_rows

router = APIRouter(prefix="/trading", tags=["market-snapshot"])


@router.get("/api/market-snapshot/kr")
async def get_kr_market_snapshot(
    response: Response,
    limit: Annotated[int, Query(ge=1, le=500)] = 20,
    stored_only: bool = False,
    view: Literal["rankings", "rows"] = "rankings",
    sort: Literal[
        "change_rate", "traded_value", "market_cap", "volume"
    ] = "change_rate",
    direction: Annotated[Literal["asc", "desc"], Query(alias="dir")] = "desc",
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    if view == "rows":
        result = await get_snapshot_rows(
            stored_only=stored_only,
            limit=limit,
            offset=offset,
            sort=sort,
            direction=direction,
        )
    else:
        if limit > 100:
            raise HTTPException(status_code=422, detail="limit must be at most 100")
        result = await get_snapshot(stored_only=stored_only, limit=limit)
    if result is None:
        raise HTTPException(status_code=404, detail="저장된 시장 스냅샷이 없습니다.")
    return result
