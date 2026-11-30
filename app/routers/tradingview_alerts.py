"""Record-only TradingView webhook receiver; this module has no order path."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.schemas.tradingview_alert import (
    TradingViewAlertPayload,
    TradingViewAlertResponse,
)
from app.services import tradingview_alerts

router = APIRouter(prefix="/trading", tags=["tradingview-alerts"])


@router.post("/api/tradingview/alerts", response_model=TradingViewAlertResponse)
async def ingest_alert(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> TradingViewAlertResponse:
    try:
        payload = TradingViewAlertPayload.model_validate_json(await request.body())
    except (ValidationError, ValueError) as exc:
        raise HTTPException(
            status_code=422, detail="Invalid TradingView alert"
        ) from exc

    inserted, received_at = await tradingview_alerts.insert_alert(db, payload)
    return TradingViewAlertResponse(
        status="inserted" if inserted else "already_present",
        duplicate_count=0 if inserted else 1,
        received_at=received_at,
    )


__all__ = ["router"]
