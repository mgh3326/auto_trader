"""hk 8701 — Binance Spot Demo order MCP tools (DEFAULT profile only).

Seven tools over :class:`SpotDemoOrderService`. They are registered only when
the existing ``BINANCE_SPOT_DEMO_ENABLED`` gate is exactly ``"true"`` (mirrored
as ``settings.BINANCE_SPOT_DEMO_ENABLED``). There is no URL argument and no new
env flag: the host is fixed by the execution client's allowlist, and every call
still constructs the client through its own fail-closed ``from_env``.

Orders are never sent from ``dry_run=True`` (the default). ``dry_run=False``
needs ``confirm=True`` and the ``approval_hash`` from the preview of the exact
same order. Spot Demo only: USD-M futures demo and live Binance are not
reachable from here.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import TYPE_CHECKING, Any

from pydantic import StrictBool

from app.services.brokers.binance.demo.ledger import BinanceDemoLedgerService
from app.services.brokers.binance.spot_demo.mcp_orders import (
    LedgerScope,
    SpotDemoOrderService,
    default_client_factory,
)

if TYPE_CHECKING:
    from fastmcp import FastMCP

BINANCE_DEMO_PREVIEW_TOOL_NAMES: frozenset[str] = frozenset(
    {"binance_demo_preview_order"}
)
BINANCE_DEMO_MUTATION_TOOL_NAMES: frozenset[str] = frozenset(
    {"binance_demo_submit_order", "binance_demo_cancel_order"}
)
BINANCE_DEMO_RECONCILE_TOOL_NAMES: frozenset[str] = frozenset(
    {"binance_demo_reconcile_orders"}
)
BINANCE_DEMO_READ_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "binance_demo_get_order",
        "binance_demo_list_orders",
        "binance_demo_get_balances",
    }
)
BINANCE_DEMO_ORDER_TOOL_NAMES: frozenset[str] = (
    BINANCE_DEMO_PREVIEW_TOOL_NAMES
    | BINANCE_DEMO_MUTATION_TOOL_NAMES
    | BINANCE_DEMO_RECONCILE_TOOL_NAMES
    | BINANCE_DEMO_READ_TOOL_NAMES
)


@asynccontextmanager
async def _default_ledger_scope() -> AsyncIterator[LedgerScope]:
    from app.core.db import AsyncSessionLocal

    async with AsyncSessionLocal() as session:
        yield LedgerScope(
            ledger=BinanceDemoLedgerService(session),
            commit=session.commit,
            rollback=session.rollback,
        )


def _default_service() -> SpotDemoOrderService:
    return SpotDemoOrderService(
        client_factory=default_client_factory,
        ledger_scope_factory=_default_ledger_scope,
    )


_service_factory = _default_service


def set_binance_demo_order_service_factory(factory: Any) -> None:
    """Override the service factory for tests."""
    global _service_factory
    _service_factory = factory


def reset_binance_demo_order_service_factory() -> None:
    global _service_factory
    _service_factory = _default_service


async def binance_demo_preview_order(
    symbol: str,
    side: str,
    type: str,  # noqa: A002
    qty: Decimal,
    price: Decimal | None = None,
    time_in_force: str | None = None,
    intent_key: str | None = None,
) -> dict[str, Any]:
    """Validate one Spot Demo order and return its approval_hash. Writes nothing."""
    return await _service_factory().preview(
        symbol=symbol,
        side=side,
        order_type=type,
        qty=qty,
        price=price,
        time_in_force=time_in_force,
        intent_key=intent_key,
    )


async def binance_demo_submit_order(
    symbol: str,
    side: str,
    type: str,  # noqa: A002
    qty: Decimal,
    price: Decimal | None = None,
    time_in_force: str | None = None,
    intent_key: str | None = None,
    approval_hash: str | None = None,
    dry_run: StrictBool = True,
    confirm: StrictBool = False,
) -> dict[str, Any]:
    """Place one Spot Demo order. dry_run=True (default) sends nothing."""
    return await _service_factory().submit(
        symbol=symbol,
        side=side,
        order_type=type,
        qty=qty,
        price=price,
        time_in_force=time_in_force,
        intent_key=intent_key,
        approval_hash=approval_hash,
        dry_run=dry_run,
        confirm=confirm,
    )


async def binance_demo_cancel_order(
    client_order_id: str,
    confirm: StrictBool = False,
) -> dict[str, Any]:
    """Cancel one ledger-owned Spot Demo order by client_order_id."""
    return await _service_factory().cancel(
        client_order_id=client_order_id, confirm=confirm
    )


async def binance_demo_get_order(client_order_id: str) -> dict[str, Any]:
    """Ledger row plus the broker's current view of one ledger-owned order."""
    return await _service_factory().get_order(client_order_id=client_order_id)


async def binance_demo_list_orders(
    limit: int = 20,
    lifecycle_state: str | None = None,
    include_broker_open_orders: StrictBool = False,
) -> dict[str, Any]:
    """Recent Spot Demo ledger rows; optionally the broker's open orders."""
    return await _service_factory().list_orders(
        limit=limit,
        lifecycle_state=lifecycle_state,
        include_broker_open_orders=include_broker_open_orders,
    )


async def binance_demo_get_balances(assets: list[str] | None = None) -> dict[str, Any]:
    """Non-zero Spot Demo balances (asset/free/locked only)."""
    return await _service_factory().get_balances(assets=assets)


async def binance_demo_reconcile_orders(
    client_order_id: str | None = None,
    dry_run: StrictBool = True,
    confirm: StrictBool = False,
    limit: int = 50,
) -> dict[str, Any]:
    """Resolve uncertain/open ledger rows from broker evidence. Never sends or cancels."""
    return await _service_factory().reconcile(
        client_order_id=client_order_id,
        dry_run=dry_run,
        confirm=confirm,
        limit=limit,
    )


def register_binance_demo_order_tools(mcp: FastMCP) -> None:
    _ = mcp.tool(
        name="binance_demo_preview_order",
        description=(
            "Validate ONE Binance Spot DEMO order (demo-api.binance.com only) "
            "against exchange filters (LOT_SIZE floor, PRICE tick, MIN_NOTIONAL, "
            "locked per-order notional cap) and the free balance. Returns an "
            "approval_hash bound to the exact symbol/side/type/qty/price (5 min). "
            "Writes nothing, sends nothing."
        ),
    )(binance_demo_preview_order)
    _ = mcp.tool(
        name="binance_demo_submit_order",
        description=(
            "Place ONE Binance Spot DEMO limit/market order. dry_run=True "
            "(default) sends nothing. dry_run=False needs confirm=True and the "
            "approval_hash from binance_demo_preview_order for the same order. "
            "The ledger claim is committed BEFORE the POST; an ambiguous result "
            "stays uncertain and is never resent (resolve with "
            "binance_demo_get_order / binance_demo_reconcile_orders). Fills are "
            "booked only from broker evidence by reconcile. Spot demo only."
        ),
    )(binance_demo_submit_order)
    _ = mcp.tool(
        name="binance_demo_cancel_order",
        description=(
            "Cancel exactly ONE Spot DEMO order that this tool wrote to the "
            "ledger, by client_order_id. confirm=False (default) only shows "
            "the target. No bulk/all/by-symbol cancel."
        ),
    )(binance_demo_cancel_order)
    _ = mcp.tool(
        name="binance_demo_get_order",
        description=(
            "Read one ledger-owned Spot DEMO order: ledger row plus the "
            "broker's current order status. Read-only."
        ),
    )(binance_demo_get_order)
    _ = mcp.tool(
        name="binance_demo_list_orders",
        description=(
            "List recent Spot DEMO ledger rows (optionally filtered by "
            "lifecycle_state) and, with include_broker_open_orders=True, the "
            "account's open broker orders flagged ledger_owned. Read-only."
        ),
    )(binance_demo_list_orders)
    _ = mcp.tool(
        name="binance_demo_get_balances",
        description=(
            "Non-zero Spot DEMO balances (asset, free, locked). Account-level "
            "flags are never returned. Read-only."
        ),
    )(binance_demo_get_balances)
    _ = mcp.tool(
        name="binance_demo_reconcile_orders",
        description=(
            "Evidence-first reconcile of this tool's non-terminal Spot DEMO "
            "ledger rows (uncertain sends and submitted orders). dry_run=True "
            "(default) plans only; dry_run=False needs confirm=True. Books "
            "filled only when the order query and myTrades agree; never sends "
            "or cancels a broker order."
        ),
    )(binance_demo_reconcile_orders)


__all__ = [
    "BINANCE_DEMO_MUTATION_TOOL_NAMES",
    "BINANCE_DEMO_ORDER_TOOL_NAMES",
    "BINANCE_DEMO_PREVIEW_TOOL_NAMES",
    "BINANCE_DEMO_READ_TOOL_NAMES",
    "BINANCE_DEMO_RECONCILE_TOOL_NAMES",
    "binance_demo_cancel_order",
    "binance_demo_get_balances",
    "binance_demo_get_order",
    "binance_demo_list_orders",
    "binance_demo_preview_order",
    "binance_demo_reconcile_orders",
    "binance_demo_submit_order",
    "register_binance_demo_order_tools",
    "reset_binance_demo_order_service_factory",
    "set_binance_demo_order_service_factory",
]
