"""hk 8543 — order draft box API for the board.

Auth (gate, board token, operator email) is enforced in ``AuthMiddleware``
before this router runs, so no database session exists for a refused request.
The GET routes use READ ONLY transactions. POST stores a draft version. The list
derives status, touch and cash on read from stored data (hk 8577): no broker
call and no quote fetch.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.services.order_drafts import board, operator_ticket, service
from app.services.order_drafts.vocabulary import (
    KIND_SIDE,
    DraftCommand,
    OrderDraftRefused,
)


class OperatorTicket(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    draft_key: str
    kind: str
    market: str
    account_mode: str
    session: str
    symbol: str
    limit_price: str
    quantity: int
    valid_until: str
    expected_version: int = Field(default=0, ge=0)
    target_price: str | None = None
    stop_price: str | None = None
    reduce_basis: str | None = None
    note: str | None = None
    group_key: str | None = None


_TICKET_FIELD_ERRORS = {
    "draft_key": "invalid_draft_key",
    "kind": "invalid_kind",
    "market": "invalid_market",
    "account_mode": "invalid_account_mode",
    "session": "invalid_session",
    "symbol": "invalid_symbol",
    "quantity": "invalid_number",
    "limit_price": "invalid_number",
    "target_price": "invalid_number",
    "stop_price": "invalid_number",
    "valid_until": "invalid_valid_until",
    "expected_version": "invalid_expected_version",
    "reduce_basis": "reduce_basis_required",
    "note": "invalid_note",
    "group_key": "invalid_group_key",
}


class _DraftRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Awaitable[Response]]:
        handler = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await handler(request)
            except RequestValidationError as exc:
                if request.method != "POST":
                    raise
                error = exc.errors()[0]
                location = error["loc"]
                code = error["type"]
                field = location[1] if len(location) == 2 else None
                detail = {"error": code}
                if isinstance(field, str):
                    if code != "extra_forbidden":
                        detail["error"] = _TICKET_FIELD_ERRORS.get(field, code)
                    # Name schema fields only. Unknown keys are caller-controlled text.
                    if field in _TICKET_FIELD_ERRORS:
                        detail["field"] = field
                raise HTTPException(status_code=422, detail=detail) from exc

        return handle


router = APIRouter(
    prefix="/trading/api/order-drafts", tags=["order-drafts"], route_class=_DraftRoute
)


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"


async def _read_only(db: AsyncSession) -> None:
    await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    await db.execute(text("SET LOCAL statement_timeout = '8000ms'"))


def _refused(exc: OrderDraftRefused) -> HTTPException:
    return HTTPException(status_code=409, detail=exc.to_detail())


@router.post("")
async def save_order_draft(
    ticket: OperatorTicket,
    response: Response,
    operator_email: Annotated[str, Header(alias="X-Operator-Email")],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, Any]:
    _no_store(response)
    side = KIND_SIDE.get(ticket.kind)
    if side is None:
        raise HTTPException(
            status_code=422, detail={"error": "invalid_kind", "field": "kind"}
        )
    fields = ticket.model_dump(exclude={"expected_version"})
    if side == "buy" and ticket.reduce_basis is not None:
        raise HTTPException(
            status_code=422,
            detail={"error": "reduce_basis_required", "field": "reduce_basis"},
        )
    if side == "sell" and ticket.reduce_basis is None:
        fields["reduce_basis"] = "operator_ticket"
    command = DraftCommand(
        **fields,
        side=side,
        currency="KRW",
        source="operator",
        created_by=f"board:{operator_email}",
    )
    try:
        async with db.begin():
            stored, replayed = await operator_ticket.save_operator_ticket(
                db,
                command,
                expected_version=ticket.expected_version,
                clock=lambda: datetime.now(UTC),
            )
    except OrderDraftRefused as exc:
        if exc.code in {"draft_not_open", "draft_not_found", "draft_version_changed"}:
            raise _refused(exc) from exc
        raise HTTPException(status_code=422, detail=exc.to_detail()) from exc
    return {"success": True, "draft": stored.as_dict(), "replayed": replayed}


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
