"""Pure sizing for a winning account add-on (hk 8080)."""

from dataclasses import dataclass
from decimal import ROUND_FLOOR, Decimal, localcontext
from fractions import Fraction
from typing import Literal

from app.services.level_plans.vocabulary import (
    CRYPTO_QTY_STEP,
    EQUITY_MARKETS,
    UPBIT_KRW_MIN_ORDER_KRW,
)

BindingConstraint = Literal[
    "account_available_cash",
    "symbol_remaining_cap",
    "sector_remaining_cap",
    "loss_limit_cap",
]
BudgetBlocker = Literal[
    "reservation_unknown",
    "cash_unknown",
    "symbol_cap_unknown",
    "sector_cap_unknown",
    "loss_cap_undefined",
    "entry_levels_unknown",
    "budget_exhausted",
    "budget_below_min_quantity",
]


@dataclass(frozen=True, slots=True)
class AccountCash:
    """Cash from one account, and its independently proven outstanding buy hold."""

    settled: Decimal | None = None
    reserved: Decimal | None = None


@dataclass(frozen=True, slots=True)
class RiskCaps:
    """Remaining add-on notional for this account and symbol, in quote currency."""

    symbol_remaining: Decimal | None = None
    sector_remaining: Decimal | None = None
    loss_limit: Decimal | None = None


@dataclass(frozen=True, slots=True)
class EntryLevels:
    first: Decimal
    support: Decimal
    stop: Decimal


def size_add_on(
    market: str,
    cash: AccountCash,
    caps: RiskCaps,
    levels: EntryLevels | None,
) -> dict:
    """Size a first tranche at its price ceiling. Any later tranche must be re-sized."""
    with localcontext(rounding=ROUND_FLOOR):
        with_reservations = (
            max(Decimal(0), cash.settled - cash.reserved)
            if cash.settled is not None and cash.reserved is not None
            else None
        )
    terms: dict[BindingConstraint, Decimal | None] = {
        "account_available_cash": with_reservations,
        "symbol_remaining_cap": caps.symbol_remaining,
        "sector_remaining_cap": caps.sector_remaining,
        "loss_limit_cap": caps.loss_limit,
    }
    blockers: list[BudgetBlocker] = []
    if cash.reserved is None:
        blockers.append("reservation_unknown")
    if cash.settled is None:
        blockers.append("cash_unknown")
    if caps.symbol_remaining is None:
        blockers.append("symbol_cap_unknown")
    if caps.sector_remaining is None:
        blockers.append("sector_cap_unknown")
    if caps.loss_limit is None:
        blockers.append("loss_cap_undefined")
    if levels is None:
        blockers.append("entry_levels_unknown")

    binding: list[BindingConstraint] = []
    cap = None
    if all(value is not None for value in terms.values()):
        minimum = min(value for value in terms.values() if value is not None)
        binding = [name for name, value in terms.items() if value == minimum]
        cap = max(Decimal(0), minimum)
        if cap == 0:
            blockers.append("budget_exhausted")

    quantity = Decimal(0)
    amount = Decimal(0)
    if levels is not None and cap is not None and not blockers:
        step = Decimal(1) if market in EQUITY_MARKETS else CRYPTO_QTY_STEP
        units = Fraction(cap) // (Fraction(levels.first) * Fraction(step))
        with localcontext(rounding=ROUND_FLOOR):
            quantity = units * step
            amount = quantity * levels.first
        if not quantity or (market == "upbit" and amount < UPBIT_KRW_MIN_ORDER_KRW):
            quantity = amount = Decimal(0)
            blockers.append("budget_below_min_quantity")

    return {
        "amount": str(amount),
        "total_cap": str(cap) if cap is not None else None,
        "binding_constraints": binding,
        "blockers": blockers,
        "settled_cash": str(cash.settled) if cash.settled is not None else None,
        "reserved_notional": str(cash.reserved) if cash.reserved is not None else None,
        "limits": {
            name: str(value) if value is not None else None
            for name, value in terms.items()
        },
        "first_price": str(levels.first) if levels is not None else None,
        "first_quantity": str(quantity),
        "second_condition": {
            "price_at_or_below": str(levels.support),
            "requires_first_fill": True,
            "requires_unchanged_thesis": True,
        }
        if levels is not None
        else None,
        "invalidation": str(levels.stop) if levels is not None else None,
    }
