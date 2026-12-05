"""hk 8471 — order requests from level plans (board).

Auth (gate, board token, operator email) is enforced in ``AuthMiddleware``
before this router runs, so no database session exists for a refused request.
``GET .../preview`` reads in a read-only transaction. ``POST`` creates once per
``request_id``: a board-channel proposal for a live account (no broker call) or
one send through the existing mock path for a mock account.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.services.order_requests import service
from app.services.order_requests.vocabulary import OrderRequestRefused

router = APIRouter(prefix="/trading/api/order-requests", tags=["order-requests"])

REQUEST_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.:-]{7,63}$"


class OrderRequestBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    plan_id: int = Field(gt=0, strict=True)
    account: str = Field(min_length=1, max_length=32)
    request_id: str = Field(pattern=REQUEST_ID_PATTERN)


def get_deps() -> service.Deps:
    return service.default_deps()


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"


def _refused(exc: OrderRequestRefused) -> HTTPException:
    return HTTPException(
        status_code=404 if exc.code == "plan_not_found" else 409,
        detail=exc.to_detail(),
    )


@router.get("/preview")
async def preview(
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db)],
    deps: Annotated[service.Deps, Depends(get_deps)],
    plan_id: Annotated[int, Query(gt=0)],
    account: Annotated[str | None, Query(min_length=1, max_length=32)] = None,
) -> dict[str, Any]:
    _no_store(response)
    await db.execute(text("SET TRANSACTION READ ONLY"))
    try:
        return await service.preview(db, plan_id=plan_id, account=account, deps=deps)
    except OrderRequestRefused as exc:
        raise _refused(exc) from exc


@router.post("")
async def create(
    body: OrderRequestBody,
    response: Response,
    deps: Annotated[service.Deps, Depends(get_deps)],
    operator_email: Annotated[str, Header(alias="X-Operator-Email")],
) -> dict[str, Any]:
    _no_store(response)
    command = service.CreateCommand(
        plan_id=body.plan_id,
        account=body.account,
        request_id=body.request_id,
        operator_email=operator_email,
    )
    try:
        return await service.create(command, deps=deps)
    except OrderRequestRefused as exc:
        raise _refused(exc) from exc
