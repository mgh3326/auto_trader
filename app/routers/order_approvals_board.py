"""hk 8469 — board approval routes for order proposals.

Auth (gate, token, operator email) is enforced in ``AuthMiddleware`` before
this router runs, so no database session exists for a refused request. Every
POST goes through ``handle_web_approval`` — the same execution core the
Telegram callback and the /invest web approval use — with the actor recorded
as ``board:<email>``. The board echoes the nonce and approval hash it read
from GET; a stale or used binding is refused before the core is called.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.core.timezone import now_kst
from app.models.order_proposals import OrderProposal
from app.services.order_proposals import telegram_callback
from app.services.trader_page.approval_inbox import TraderApprovalInboxService

router = APIRouter(prefix="/trading/api/order-approvals", tags=["order-approvals"])

#: Closed refusal codes for a POST whose binding no longer matches.
BINDING_REFUSALS = frozenset(
    {"proposal_not_found", "binding_missing", "nonce_used", "binding_stale"}
)


class BoardApprovalRequest(BaseModel):
    nonce: str = Field(min_length=1, max_length=128)
    approval_hash: str = Field(min_length=1, max_length=256)
    confirmation_token: str | None = Field(default=None, max_length=256)


def _no_store(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"


async def _bindings(
    db: AsyncSession, proposal_ids: list[uuid.UUID]
) -> dict[str, OrderProposal]:
    if not proposal_ids:
        return {}
    rows = (
        await db.scalars(
            select(OrderProposal)
            .where(OrderProposal.proposal_id.in_(proposal_ids))
            .execution_options(populate_existing=True)
        )
    ).all()
    return {str(row.proposal_id): row for row in rows}


def _binding_fields(group: OrderProposal | None) -> dict[str, Any]:
    if group is None:
        return {
            "nonce": None,
            "approval_hash": None,
            "approval_channel": None,
            "target_broker_order_id": None,
            "target_order_snapshot": None,
        }
    source_asof = group.source_asof if isinstance(group.source_asof, dict) else {}
    return {
        "nonce": group.approval_nonce if group.approval_nonce_used_at is None else None,
        "approval_hash": group.approval_dispatch_membership_digest,
        "approval_channel": group.approval_channel or "telegram",
        # cancel/replace: the order the approval acts on and its frozen state.
        "target_broker_order_id": group.target_broker_order_id,
        "target_order_snapshot": source_asof.get("target_order_snapshot"),
    }


def _board_supports(group: OrderProposal | None) -> bool:
    # Historical proposals have NULL action, which means place.
    return group is not None and group.action in (None, "place")


def binding_refusal(
    group: OrderProposal | None, *, nonce: str, approval_hash: str
) -> str | None:
    """Return a closed refusal code when the echoed binding is not current."""
    if group is None:
        return "proposal_not_found"
    if not group.approval_nonce or not group.approval_dispatch_membership_digest:
        return "binding_missing"
    if group.approval_nonce == nonce and group.approval_nonce_used_at is not None:
        return "nonce_used"
    if (
        group.approval_nonce != nonce
        or group.approval_dispatch_membership_digest != approval_hash
        or group.approval_nonce_used_at is not None
    ):
        return "binding_stale"
    return None


@router.get("/pending")
async def list_pending(
    response: Response, db: Annotated[AsyncSession, Depends(get_db)]
) -> dict[str, Any]:
    _no_store(response)
    inbox = await TraderApprovalInboxService(db, now=now_kst()).list_inbox()
    place_items = [item for item in inbox.items if item.action == "place"]
    groups = await _bindings(db, [uuid.UUID(item.proposal_id) for item in place_items])
    items = [
        {
            **item.model_dump(mode="json"),
            **_binding_fields(groups[item.proposal_id]),
        }
        for item in place_items
        if _board_supports(groups.get(item.proposal_id))
    ]
    return {
        "as_of": inbox.as_of.isoformat(),
        "count": len(items),
        "items": items,
    }


@router.get("/{proposal_id}")
async def get_one(
    proposal_id: uuid.UUID,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, Any]:
    _no_store(response)
    detail = await TraderApprovalInboxService(db, now=now_kst()).get_item(proposal_id)
    if detail is None or detail.item.action != "place":
        raise HTTPException(status_code=404, detail="proposal_not_found")
    groups = await _bindings(db, [proposal_id])
    group = groups.get(str(proposal_id))
    if not _board_supports(group):
        raise HTTPException(status_code=404, detail="proposal_not_found")
    return {
        "as_of": detail.as_of.isoformat(),
        "item": {
            **detail.item.model_dump(mode="json"),
            **_binding_fields(group),
        },
    }


async def _execute(
    *,
    proposal_id: uuid.UUID,
    action: str,
    body: BoardApprovalRequest,
    operator_email: str,
    db: AsyncSession,
) -> dict[str, Any]:
    group = (await _bindings(db, [proposal_id])).get(str(proposal_id))
    if group is not None and not _board_supports(group):
        refusal = "board_action_unsupported"
    elif action == "loss-cut-confirm" and not body.confirmation_token:
        refusal = "confirmation_token_required"
    else:
        refusal = binding_refusal(
            group, nonce=body.nonce, approval_hash=body.approval_hash
        )
    # Release the read transaction before the core opens its own sessions.
    await db.rollback()
    if refusal is not None:
        status_code = {
            "proposal_not_found": 404,
            "confirmation_token_required": 400,
        }.get(refusal, 409)
        raise HTTPException(status_code=status_code, detail={"error": refusal})
    return await telegram_callback.handle_web_approval(
        proposal_id,
        action=action,
        actor_subject=f"board:{operator_email}",
        now=now_kst(),
        confirmation_token=body.confirmation_token,
        expected_binding=(body.nonce, body.approval_hash),
    )


@router.post("/{proposal_id}/approve")
async def approve(
    proposal_id: uuid.UUID,
    body: BoardApprovalRequest,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db)],
    operator_email: Annotated[str, Header(alias="X-Operator-Email")],
) -> dict[str, Any]:
    _no_store(response)
    return await _execute(
        proposal_id=proposal_id,
        action="approve",
        body=body,
        operator_email=operator_email,
        db=db,
    )


@router.post("/{proposal_id}/deny")
async def deny(
    proposal_id: uuid.UUID,
    body: BoardApprovalRequest,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db)],
    operator_email: Annotated[str, Header(alias="X-Operator-Email")],
) -> dict[str, Any]:
    _no_store(response)
    return await _execute(
        proposal_id=proposal_id,
        action="deny",
        body=body,
        operator_email=operator_email,
        db=db,
    )


@router.post("/{proposal_id}/loss-cut-confirm")
async def loss_cut_confirm(
    proposal_id: uuid.UUID,
    body: BoardApprovalRequest,
    response: Response,
    db: Annotated[AsyncSession, Depends(get_db)],
    operator_email: Annotated[str, Header(alias="X-Operator-Email")],
) -> dict[str, Any]:
    _no_store(response)
    return await _execute(
        proposal_id=proposal_id,
        action="loss-cut-confirm",
        body=body,
        operator_email=operator_email,
        db=db,
    )
