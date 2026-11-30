"""Pure planning for one demo mirror leg (hk 7516). No I/O.

The IOC limit rule is the P4 rule: a BUY is priced at the demo ask times
``1 + PRICE_BOUND`` (rounded down to the tick), a SELL at the demo bid times
``1 - PRICE_BOUND`` (rounded up). Every refusal is a closed reason; nothing
here guesses a missing value.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation

from app.services.brokers.binance.usdm_demo_live_pair.constants import (
    LEG_NOTIONAL_CAP,
    MAX_BOOK_AGE_MS,
    PRICE_BOUND,
)
from app.services.brokers.binance.usdm_demo_live_pair.p4_journal import P4Action

REFUSAL_REASONS = frozenset(
    {
        "book_stale",
        "book_crossed",
        "book_invalid",
        "filters_invalid",
        "qty_off_step",
        "qty_below_lot",
        "qty_above_lot",
        "notional_over_cap",
        "min_notional",
        "price_outside_filter",
        "no_demo_position_to_exit",
        "exit_below_lot",
    }
)


class PlanRefused(ValueError):
    """A demo leg must not be sent; ``reason`` is one of ``REFUSAL_REASONS``."""

    def __init__(self, reason: str) -> None:
        if reason not in REFUSAL_REASONS:
            raise ValueError("unknown refusal reason")
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class DemoBook:
    bid: Decimal
    ask: Decimal
    time_ms: int


@dataclass(frozen=True)
class SymbolFilters:
    min_qty: Decimal
    max_qty: Decimal
    step: Decimal
    min_notional: Decimal
    tick: Decimal
    min_price: Decimal
    max_price: Decimal


@dataclass(frozen=True)
class DemoLeg:
    symbol: str
    side: str
    qty: Decimal
    price: Decimal
    reduce_only: bool
    client_order_id: str
    reference: Decimal
    pair_of: str


def _positive(value: object) -> Decimal:
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError):
        raise PlanRefused("filters_invalid") from None
    if not parsed.is_finite() or parsed <= 0:
        raise PlanRefused("filters_invalid")
    return parsed


def parse_filters(info: Mapping[str, object]) -> SymbolFilters:
    """Parse one demo ``exchangeInfo`` symbol row into the filters a leg needs."""
    try:
        by_type = {item["filterType"]: item for item in info["filters"]}  # type: ignore[index]
        lot = by_type["LOT_SIZE"]
        price = by_type["PRICE_FILTER"]
        notional = by_type["MIN_NOTIONAL"]
        return SymbolFilters(
            min_qty=_positive(lot["minQty"]),
            max_qty=_positive(lot["maxQty"]),
            step=_positive(lot["stepSize"]),
            min_notional=_positive(notional["notional"]),
            tick=_positive(price["tickSize"]),
            min_price=_positive(price["minPrice"]),
            max_price=_positive(price["maxPrice"]),
        )
    except (KeyError, TypeError):
        raise PlanRefused("filters_invalid") from None


def client_order_id(claim_key: str) -> str:
    """Deterministic demo id for one P4 claim: 32 chars, Binance-safe charset."""
    return "pl" + hashlib.sha256(claim_key.encode()).hexdigest()[:30]


def ioc_price(
    side: str, reference: Decimal, tick: Decimal, lo: Decimal, hi: Decimal
) -> Decimal:
    if side == "BUY":
        raw = reference * (1 + PRICE_BOUND)
        price = (raw / tick).to_integral_value(rounding=ROUND_FLOOR) * tick
    elif side == "SELL":
        raw = reference * (1 - PRICE_BOUND)
        price = (raw / tick).to_integral_value(rounding=ROUND_CEILING) * tick
    else:
        raise PlanRefused("book_invalid")
    if not lo <= price <= hi or price <= 0:
        raise PlanRefused("price_outside_filter")
    return price


def book_reference(side: str, book: DemoBook, now_ms: int) -> Decimal:
    """Demo price the leg is measured against: ask for BUY, bid for SELL."""
    if not 0 <= now_ms - book.time_ms <= MAX_BOOK_AGE_MS:
        raise PlanRefused("book_stale")
    if (
        book.bid <= 0
        or book.ask <= 0
        or not book.bid.is_finite()
        or not book.ask.is_finite()
    ):
        raise PlanRefused("book_invalid")
    if book.bid > book.ask:
        raise PlanRefused("book_crossed")
    return book.ask if side == "BUY" else book.bid


def plan_mirror(
    action: P4Action,
    *,
    book: DemoBook,
    filters: SymbolFilters,
    now_ms: int,
    demo_position: Decimal,
) -> DemoLeg:
    """Plan the demo leg that mirrors one live action.

    Entries (``not action.is_exit``) use the live quantity and are capped by
    ``LEG_NOTIONAL_CAP``. Exits are reduce-only and never larger than the demo
    position actually held on the symbol, so a demo leg can never open exposure.
    """
    reference = book_reference(action.side, book, now_ms)
    if action.is_exit:
        held = abs(demo_position)
        # A P4 exit must close the side the demo account actually holds.
        closes_long = action.side == "SELL"
        if held == 0 or closes_long != (demo_position > 0):
            raise PlanRefused("no_demo_position_to_exit")
        side = action.side
        qty = min(action.qty, held)
        qty = (qty / filters.step).to_integral_value(
            rounding=ROUND_FLOOR
        ) * filters.step
        if qty < filters.min_qty:
            raise PlanRefused("exit_below_lot")
        reduce_only = True
    else:
        side = action.side
        qty = action.qty
        reduce_only = False
        if qty % filters.step != 0:
            raise PlanRefused("qty_off_step")
        if qty < filters.min_qty:
            raise PlanRefused("qty_below_lot")
        if qty > filters.max_qty:
            raise PlanRefused("qty_above_lot")
    if side not in {"BUY", "SELL"}:
        raise PlanRefused("book_invalid")
    price = ioc_price(
        side, reference, filters.tick, filters.min_price, filters.max_price
    )
    if not reduce_only:
        # The cap binds what can actually fill: the IOC limit, not the reference.
        notional = qty * price
        if notional > LEG_NOTIONAL_CAP:
            raise PlanRefused("notional_over_cap")
        if notional < filters.min_notional:
            raise PlanRefused("min_notional")
    return DemoLeg(
        symbol=action.symbol,
        side=side,
        qty=qty,
        price=price,
        reduce_only=reduce_only,
        client_order_id=client_order_id(action.claim_key),
        reference=reference,
        pair_of=action.claim_key,
    )
