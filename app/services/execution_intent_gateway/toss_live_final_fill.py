"""hk 8354 — how a live Toss US order counts as settled (the rule-A analogue).

A live Toss order of an E1 level plan intent counts as settled only when

* the order-detail evidence the reconcile kernel persisted for it is terminal — the
  Toss status it recorded is ``FILLED``, ``CANCELED`` or ``REJECTED`` and carries the
  broker's ``filledQuantity``,
* and that quantity equals what ``execution_ledger_in_effect`` books for the order.

Neither half alone proves anything. An order the forwarder only had acknowledged
has no terminal status (its ledger row is ``accepted``/``pending``): an empty
execution ledger beside an ACK is *not zero*, it is an order that may still fill.
A canceled or rejected order with no recorded quantity is unknown, never zero.

The reads are the ``review.toss_live_order_ledger`` row the reconcile kernel wrote
from ``GET /orders/{orderId}`` (ROB-529/ROB-407) and ``execution_ledger``. This
module never calls the broker and never writes a row: it reads the record the same
way for the issuer, the gateway's plan guard and the tests.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Final

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.execution_ledger import ExecutionLedger, execution_ledger_in_effect
from app.services.execution_intent_gateway.decisions import (
    NEVER_SENT_STATES,
    ChildSnapshot,
    _root_of,
)

#: The Toss order statuses that can no longer change. ``PENDING``, ``PARTIAL_FILLED``
#: and ``REPLACED`` (its replacement is another order) are not among them.
TERMINAL_BROKER_STATUSES: Final[frozenset[str]] = frozenset(
    {"FILLED", "CANCELED", "REJECTED"}
)

#: The local ledger states those terminal statuses are written as. ``replaced`` and
#: ``partial`` are open: the lineage has not finished.
SETTLED_LEDGER_STATUSES: Final[frozenset[str]] = frozenset(
    {"filled", "cancelled", "expired", "rejected"}
)


@dataclass(frozen=True, slots=True)
class TossSettled:
    """One settled order: its root key and the final cumulative quantity."""

    root_key: str
    final_filled_qty: int


@dataclass(frozen=True, slots=True)
class _Record:
    symbol: str
    side: str
    filled_qty: int


_LEDGER_ROWS = text(
    "SELECT broker_order_id, symbol, side, status, broker_status, filled_qty, "
    "requires_manual_review, raw_response FROM review.toss_live_order_ledger "
    "WHERE broker_order_id = ANY(:ids)"
)


def _explicit_filled_qty(raw: object, *, order_id: str) -> int | None:
    """The broker's explicit cumulative quantity from a stored order snapshot.

    The snapshot is ``GET /orders/{orderId}`` as the reconcile kernel persisted it in
    ``raw_response`` (``execution.filledQuantity``). That kernel leaves ``filled_qty``
    NULL on its no-fill branch, so a terminal zero-fill cancel or rejection carries
    its quantity only here. ``None`` when the snapshot does not carry a readable
    integer — a missing quantity stays unknown, never read as a zero fill.

    🔴 The snapshot must name the order it is stored under: the reconcile path
    classifies the fetched DTO without comparing its ``orderId`` to the requested
    one, so a mismatched detail (order B's cancel under order A's row) would
    otherwise settle A. A missing or different ``orderId`` is not evidence about
    this order.
    """
    if not isinstance(raw, dict):
        return None
    if str(raw.get("orderId") or "").strip() != order_id.strip():
        return None
    execution = raw.get("execution")
    if not isinstance(execution, dict):
        return None
    value = execution.get("filledQuantity")
    if value is None or isinstance(value, bool):
        return None
    try:
        quantity = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    if (
        not quantity.is_finite()
        or quantity < 0
        or quantity != quantity.to_integral_value()
    ):
        return None
    return int(quantity)


async def read_toss_settlement(
    session: AsyncSession, orders: Mapping[str, str]
) -> dict[str, TossSettled]:
    """The roots whose recorded terminal order detail still equals the ledger.

    ``orders`` maps each order root (the E1 submit key) to the Toss ``orderId`` its
    child recorded. A root is settled only when exactly one ledger row carries that
    order id, that row is terminal, its persisted broker snapshot carries an explicit
    **whole-share** cumulative ``execution.filledQuantity`` (a booked column, when
    present, must agree — the kernel rounds it to eight decimals, so it alone is not
    evidence), and the in-effect execution ledger books exactly that quantity for
    the order. Everything else — no row, an open status, a missing or fractional
    snapshot quantity, a manual-review flag, a disagreement, an unreadable ledger —
    is not settled.
    """
    wanted = {root: oid for root, oid in orders.items() if oid}
    if not wanted:
        return {}
    rows = await _terminal_rows(session, sorted(set(wanted.values())))
    settled: dict[str, TossSettled] = {}
    for root, order_id in wanted.items():
        record = rows.get(order_id)
        if record is None:
            continue
        booked = await _booked_qty(
            session, symbol=record.symbol, side=record.side, order_id=order_id
        )
        if booked is None or booked != record.filled_qty:
            continue
        settled[root] = TossSettled(root_key=root, final_filled_qty=booked)
    return settled


def toss_order_ids_of(
    children: Sequence[ChildSnapshot], roots: Iterable[str]
) -> dict[str, str]:
    """Each order root's Toss ``orderId``, from the child that sent it.

    A submit or amend records the broker order id on its own child; a root whose
    only records are a cancel or that never reached the broker has no order id and
    maps to ``""``, which :func:`read_toss_settlement` never settles.
    """
    by_key = {child.idempotency_key: child for child in children}
    order_ids: dict[str, str] = {}
    for child in children:
        if child.action not in ("submit", "amend"):
            continue
        if child.state in NEVER_SENT_STATES or not child.broker_order_id:
            continue
        root = _root_of(child.idempotency_key, by_key)
        if root is not None:
            order_ids.setdefault(root, child.broker_order_id)
    return {root: order_ids.get(root, "") for root in roots}


async def _terminal_rows(
    session: AsyncSession, order_ids: Iterable[str]
) -> dict[str, _Record]:
    """One terminal record per order id; an ambiguous id maps to nothing."""
    found: dict[str, list[_Record]] = {}
    result = await session.execute(_LEDGER_ROWS, {"ids": list(order_ids)})
    for row in result.all():
        if (
            str(row.broker_status or "").upper() not in TERMINAL_BROKER_STATUSES
            or str(row.status) not in SETTLED_LEDGER_STATUSES
            or row.requires_manual_review
        ):
            continue
        # The broker's own cumulative quantity in the terminal snapshot is the
        # evidence, always — the booked column is the kernel's rounded delta
        # (``Numeric(20, 8)``), so a fractional broker total can hide behind a
        # whole booked one. No snapshot quantity means the row proves nothing.
        quantity = _explicit_filled_qty(
            row.raw_response, order_id=str(row.broker_order_id or "")
        )
        if quantity is None:
            continue
        if row.filled_qty is not None:
            # Both exist: they must agree, or the row is contradictory evidence.
            booked = Decimal(row.filled_qty)
            if (
                not booked.is_finite()
                or booked != booked.to_integral_value()
                or booked < 0
                or int(booked) != quantity
            ):
                continue
        found.setdefault(str(row.broker_order_id), []).append(
            _Record(symbol=str(row.symbol), side=str(row.side), filled_qty=quantity)
        )
    return {order_id: rows[0] for order_id, rows in found.items() if len(rows) == 1}


async def _booked_qty(
    session: AsyncSession, *, symbol: str, side: str, order_id: str
) -> int | None:
    """What ``execution_ledger_in_effect`` books for the Toss order, or ``None``."""
    # The ledger package is imported inside the read: this package must stay
    # import-pure of it (the gateway's own static guard).
    from app.services.execution_ledger.supersede import supersede_provisional

    rows = list(
        await session.scalars(
            select(ExecutionLedger).where(
                ExecutionLedger.broker == "toss",
                ExecutionLedger.account_mode == "live",
                ExecutionLedger.instrument_type == "equity_us",
                ExecutionLedger.currency == "USD",
                ExecutionLedger.broker_order_id == order_id,
                execution_ledger_in_effect(),
            )
        )
    )
    if any(row.symbol.casefold() != symbol.casefold() for row in rows):
        return None
    if any(row.side != side for row in rows):
        return None
    # A fill normally lands twice (a websocket row and the reconciler's row); an
    # authoritative row covers its duplicate, so the total is the broker's cumulative
    # quantity, not twice it.
    kept, _ = supersede_provisional(rows)
    total = sum((row.filled_qty for row in kept), Decimal("0"))
    if not total.is_finite() or total < 0 or total != total.to_integral_value():
        return None
    return int(total)


__all__ = [
    "SETTLED_LEDGER_STATUSES",
    "TERMINAL_BROKER_STATUSES",
    "TossSettled",
    "read_toss_settlement",
    "toss_order_ids_of",
]
