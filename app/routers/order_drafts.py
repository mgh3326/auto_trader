"""hk 8543 — read-only order draft box API for the board.

Auth (gate, board token, operator email) is enforced in ``AuthMiddleware``
before this router runs, so no database session exists for a refused request.
Both routes read in a READ ONLY transaction; nothing here writes. The list also
derives status, touch and cash on read from stored data (hk 8577): no broker
call and no quote fetch.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.services.order_drafts import board, service
from app.services.order_drafts.vocabulary import OrderDraftRefused

router = APIRouter(prefix="/trading/api/order-drafts", tags=["order-drafts"])


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"


async def _read_only(db: AsyncSession) -> None:
    await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    await db.execute(text("SET LOCAL statement_timeout = '8000ms'"))


def _refused(exc: OrderDraftRefused) -> HTTPException:
    return HTTPException(status_code=409, detail=exc.to_detail())


@router.get("")
async def list_order_drafts(
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db)],
    open_only: Annotated[bool, Query(alias="open")] = True,
    market: Annotated[str | None, Query(min_length=1, max_length=16)] = None,
    account_mode: Annotated[str | None, Query(min_length=1, max_length=32)] = None,
    group_key: Annotated[str | None, Query(min_length=1, max_length=128)] = None,
) -> dict[str, Any]:
    _no_store(response)
    await _read_only(db)
    now = datetime.now(UTC)
    try:
        groups = await service.list_drafts(
            db,
            open_only=open_only,
            market=market,
            account_mode=account_mode,
            group_key=group_key,
            now=now,
        )
    except OrderDraftRefused as exc:
        raise _refused(exc) from exc
    everything_open = await service.list_drafts(db, open_only=True, now=now)
    view = await board.board_view(db, groups, everything_open, now=now)
    return {"success": True, **view}


@router.get("/{draft_key}")
async def get_order_draft(
    draft_key: str,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, Any]:
    _no_store(response)
    await _read_only(db)
    try:
        versions = await service.get_draft(db, draft_key)
    except OrderDraftRefused as exc:
        raise _refused(exc) from exc
    if versions is None:
        raise HTTPException(status_code=404, detail={"error": "draft_not_found"})
    return {
        "success": True,
        "draft_key": draft_key,
        "versions": [version.as_dict() for version in versions],
    }
