"""On-demand KR whole-market data, gated by the research-minutes token."""

from typing import Annotated, Any

from fastapi import APIRouter, HTTPException, Query, Response

from app.services.kr_market_daily.snapshot import get_snapshot

router = APIRouter(prefix="/trading", tags=["market-snapshot"])


@router.get("/api/market-snapshot/kr")
async def get_kr_market_snapshot(
    response: Response,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    stored_only: bool = False,
) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    result = await get_snapshot(stored_only=stored_only, limit=limit)
    if result is None:
        raise HTTPException(status_code=404, detail="저장된 시장 스냅샷이 없습니다.")
    return result
