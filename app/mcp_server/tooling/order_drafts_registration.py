"""Registration for the board order draft box (hk 8543).

DEFAULT profile only, behind ``ORDER_DRAFTS_ENABLED`` (default off). Saving a
draft stores one version and nothing else: no order, order proposal, Telegram
message, auto-approval, reservation, E1 intent or Fillwire watch. The package
imports no broker, order, proposal, execution-intent or ledger module.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sqlalchemy import text

from app.services.order_drafts import service
from app.services.order_drafts.vocabulary import DraftCommand, OrderDraftRefused

if TYPE_CHECKING:
    from fastmcp import FastMCP

ORDER_DRAFT_TOOL_NAMES: set[str] = {
    "order_draft_save",
    "order_draft_withdraw",
    "order_draft_list",
    "order_draft_skip",
}


def _session():
    from app.core.db import AsyncSessionLocal

    return AsyncSessionLocal()


async def order_draft_save(
    draft_key: str,
    kind: str,
    account_mode: str,
    market: str,
    symbol: str,
    session: str,
    side: str,
    valid_until: str,
    created_by: str,
    source: str = "dots",
    trigger: dict[str, Any] | None = None,
    limit_price: str | None = None,
    quantity: str | None = None,
    max_notional: str | None = None,
    currency: str | None = None,
    target_price: str | None = None,
    stop_price: str | None = None,
    reduce_basis: str | None = None,
    quote_price: str | None = None,
    quote_observed_at: str | None = None,
    group_key: str | None = None,
    source_ref: dict[str, Any] | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    """Store one draft version. Saves nothing else."""
    if source == "operator":
        refusal = OrderDraftRefused("invalid_source", field="source")
        return {"success": False, **refusal.to_detail()}
    command = DraftCommand(
        draft_key=draft_key,
        kind=kind,
        account_mode=account_mode,
        market=market,
        symbol=symbol,
        session=session,
        side=side,
        valid_until=valid_until,
        created_by=created_by,
        source=source,
        trigger=trigger,
        limit_price=limit_price,
        quantity=quantity,
        max_notional=max_notional,
        currency=currency,
        target_price=target_price,
        stop_price=stop_price,
        reduce_basis=reduce_basis,
        quote_price=quote_price,
        quote_observed_at=quote_observed_at,
        group_key=group_key,
        source_ref=source_ref,
        note=note,
    )
    try:
        async with _session() as db:
            async with db.begin():
                stored = await service.save_draft(db, command)
    except OrderDraftRefused as exc:
        return {"success": False, **exc.to_detail()}
    return {"success": True, "draft": stored.as_dict()}


async def order_draft_withdraw(
    draft_key: str, actor: str, reason: str | None = None
) -> dict[str, Any]:
    """Withdraw the latest version of a draft (append-only event)."""
    try:
        async with _session() as db:
            async with db.begin():
                stored = await service.withdraw_draft(
                    db, draft_key, actor=actor, reason=reason
                )
    except OrderDraftRefused as exc:
        return {"success": False, **exc.to_detail()}
    return {"success": True, "draft": stored.as_dict()}


async def order_draft_skip(
    draft_key: str, version: int, actor: str, reason: str
) -> dict[str, Any]:
    """Record that the operator skipped one version (append-only event)."""
    try:
        async with _session() as db:
            async with db.begin():
                stored = await service.skip_draft(
                    db, draft_key, version=version, actor=actor, reason=reason
                )
    except OrderDraftRefused as exc:
        return {"success": False, **exc.to_detail()}
    return {"success": True, "draft": stored.as_dict()}


async def order_draft_list(
    open_only: bool = False,
    market: str | None = None,
    account_mode: str | None = None,
    group_key: str | None = None,
) -> dict[str, Any]:
    """List the latest version of every draft, grouped by ``group_key``."""
    try:
        async with _session() as db:
            await db.execute(text("SET TRANSACTION READ ONLY"))
            groups = await service.list_drafts(
                db,
                open_only=open_only,
                market=market,
                account_mode=account_mode,
                group_key=group_key,
            )
    except OrderDraftRefused as exc:
        return {"success": False, **exc.to_detail()}
    return {
        "success": True,
        "groups": [group.as_dict() for group in groups],
    }


def register_order_draft_tools(mcp: FastMCP) -> None:
    _ = mcp.tool(
        name="order_draft_save",
        description=(
            "Save one version of an order draft (buy, add_on, reduce or "
            "cash_raise) to the board draft box. A new draft_key starts at "
            "version 1; saving an existing draft_key writes the next version and "
            "a superseded event for the previous one. This places no order, "
            "creates no order proposal, sends no Telegram message, reserves no "
            "money and reaches no broker, E1 intent or ledger. Sizes are exact "
            "decimal strings; at least one of quantity/max_notional is required. "
            "On refusal returns success=false with a closed error code."
        ),
    )(order_draft_save)
    _ = mcp.tool(
        name="order_draft_withdraw",
        description=(
            "Withdraw the latest version of one draft by writing an append-only "
            "withdrawn event. It does not touch any order or proposal. Refuses "
            "with draft_not_found or draft_not_open."
        ),
    )(order_draft_withdraw)
    _ = mcp.tool(
        name="order_draft_list",
        description=(
            "List the latest version of every stored draft, grouped by group_key "
            "so alternatives sit together. open_only=true keeps drafts whose "
            "latest version is not withdrawn/superseded/skipped and whose "
            "valid_until is in the future. Read-only; exact decimal strings."
        ),
    )(order_draft_list)
    _ = mcp.tool(
        name="order_draft_skip",
        description=(
            "Record that the operator skipped one version of a draft by writing "
            "an append-only skipped event with actor and reason. version must be "
            "the latest version of that draft_key. It does not touch any order "
            "or proposal. Refuses with draft_not_found, draft_not_open, "
            "invalid_actor or invalid_note."
        ),
    )(order_draft_skip)


__all__ = [
    "ORDER_DRAFT_TOOL_NAMES",
    "order_draft_list",
    "order_draft_save",
    "order_draft_skip",
    "order_draft_withdraw",
    "register_order_draft_tools",
]
