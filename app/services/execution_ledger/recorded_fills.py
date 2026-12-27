"""Recorded fill evidence for the reconcile evidence boundary (hk 4606).

The reconcile kernels (KIS US and Toss, both ``full`` and ``terminal_only``)
must not close an order on broker terminal no-fill evidence when positive
fills were already recorded for the same order identity — either on the live
order ledger row itself or in ``execution_ledger``. This module provides the
shared read that sums the in-effect recorded quantity for one order so the
boundary classifier can mark such evidence ``contradictory``.

Order identity follows ``app/services/execution_ledger/supersede.py``:
``(broker, account_mode, instrument_type, symbol, side, currency,
normalize_order_id(broker_order_id), trading_day)``. When the reconcile row
cannot prove a field (``symbol``/``side``/``currency`` empty, or no order
time so a KIS trading day cannot be derived), that position matches any
candidate — the read errs toward counting fills, i.e. toward contradiction,
never toward silently closing the order. The trading-day position is the
one deliberate exception: KIS order numbers are reused across days, and a
DAY order's fills necessarily share its trading day, so a provable order
day is matched strictly — a different-day fill under the same normalized
id belongs to a different order and must not count.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.execution_ledger import ExecutionLedger, execution_ledger_in_effect
from app.services.execution_ledger.supersede import (
    _symbol_key,
    is_authoritative,
    normalize_order_id,
    order_identity,
    order_trading_day,
    supersede_provisional,
)


def order_identity_from_fields(
    *,
    broker: str,
    instrument_type: str,
    symbol: str | None,
    side: str | None,
    currency: str | None,
    broker_order_id: str | None,
    order_time: datetime | None,
) -> tuple[Any, ...] | None:
    """The order-side identity used to match recorded fill rows.

    Positions the reconcile row cannot prove are ``None`` and act as
    wildcards in ``order_identity_matches`` (they narrow the candidate set
    less, never more). Returns ``None`` when the order id is blank — a row
    with no broker order id can never own recorded fills.
    """
    order_id = normalize_order_id(broker_order_id)
    if not order_id:
        return None
    symbol_key = _symbol_key(instrument_type, symbol)
    side_key = str(side or "").strip().lower()
    currency_key = str(currency or "").strip().upper()
    trading_day: Any = None
    if broker == "kis" and order_time is not None:
        trading_day = order_trading_day(broker, instrument_type, order_time)
    return (
        broker,
        "live",
        instrument_type,
        symbol_key or None,
        side_key or None,
        currency_key or None,
        order_id,
        trading_day,
    )


def order_identity_matches(
    order: tuple[Any, ...], fill_identity: tuple[Any, ...]
) -> bool:
    """Fill identity belongs to the order, with ``None`` as an order-side wildcard."""
    for wanted, actual in zip(order, fill_identity, strict=True):
        if wanted is not None and wanted != actual:
            return False
    return True


async def recorded_fill_rows_for_order(
    db: AsyncSession,
    *,
    broker: str,
    instrument_type: str,
    symbol: str | None,
    side: str | None,
    currency: str | None,
    broker_order_id: str | None,
    order_time: datetime | None,
) -> list[ExecutionLedger]:
    """In-effect ledger rows recorded for this order identity (no supersede)."""
    order = order_identity_from_fields(
        broker=broker,
        instrument_type=instrument_type,
        symbol=symbol,
        side=side,
        currency=currency,
        broker_order_id=broker_order_id,
        order_time=order_time,
    )
    if order is None:
        return []
    order_id = order[6]
    result = await db.execute(
        select(ExecutionLedger).where(
            ExecutionLedger.broker == broker,
            ExecutionLedger.account_mode == "live",
            func.ltrim(ExecutionLedger.broker_order_id, "0") == order_id.lstrip("0"),
            execution_ledger_in_effect(),
        )
    )
    return [
        row
        for row in result.scalars().all()
        if order_identity_matches(order, order_identity(row))
    ]


async def recorded_fill_qty_for_order(
    db: AsyncSession,
    *,
    broker: str,
    instrument_type: str,
    symbol: str | None,
    side: str | None,
    currency: str | None,
    broker_order_id: str | None,
    order_time: datetime | None,
) -> Decimal:
    """Positive in-effect fill qty already recorded for this order identity."""
    rows = await recorded_fill_rows_for_order(
        db,
        broker=broker,
        instrument_type=instrument_type,
        symbol=symbol,
        side=side,
        currency=currency,
        broker_order_id=broker_order_id,
        order_time=order_time,
    )
    return sum((row.filled_qty for row in rows), Decimal("0"))


@dataclass(frozen=True)
class OrderFillFacts:
    quantity: Decimal
    filled_at: datetime
    fee: Decimal | None


def order_fill_facts(
    rows: list[ExecutionLedger], currency: str | None, broker_quantity: Decimal
) -> tuple[OrderFillFacts | None, str | None]:
    """Prove the cumulative fill time independently of fee availability."""
    if not rows:
        return None, "fill_facts_missing"
    kept, _ = supersede_provisional(rows)
    quantity = sum((row.filled_qty for row in kept), Decimal(0))
    unit = Decimal("0.00000001")
    if quantity.quantize(unit) != broker_quantity.quantize(unit):
        return None, "fill_facts_quantity_mismatch"
    if any(
        row.filled_at_basis in {"broker_order_time", "observed_at"}
        or (is_authoritative(row) and row.fill_seq == 0)
        for row in kept
    ):
        return None, "fill_facts_time_unproven"

    filled_at = max(
        row.filled_at if row.filled_at.tzinfo else row.filled_at.replace(tzinfo=UTC)
        for row in kept
    )
    fee = Decimal(0)
    for row in kept:
        if (
            row.fee_amount is None
            or not row.fee_currency
            or row.fee_currency.upper() != (currency or "").upper()
            or row.fee_basis == "not_provided"
            or (row.fee_basis is None and row.fee_amount <= 0)
        ):
            return OrderFillFacts(quantity, filled_at, None), None
        fee += row.fee_amount
    return OrderFillFacts(quantity, filled_at, fee), None


async def load_order_fill_facts(
    db: AsyncSession,
    *,
    broker: str,
    instrument_type: str,
    symbol: str | None,
    side: str | None,
    currency: str | None,
    broker_order_id: str | None,
    order_time: datetime | None,
    broker_quantity: Decimal,
) -> tuple[OrderFillFacts | None, str | None]:
    rows = await recorded_fill_rows_for_order(
        db,
        broker=broker,
        instrument_type=instrument_type,
        symbol=symbol,
        side=side,
        currency=currency,
        broker_order_id=broker_order_id,
        order_time=order_time,
    )
    return order_fill_facts(rows, currency, broker_quantity)
