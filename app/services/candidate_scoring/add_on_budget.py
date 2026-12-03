"""Pure sizing for a scored add-on plan in its quote currency."""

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
    "estimated_loss_budget",
    "loss_limit_cap",  # existing stored runs
]
BudgetBlocker = Literal[
    "reservation_unknown",
    "cash_unknown",
    "symbol_cap_unknown",
    "sector_cap_unknown",
    "loss_cap_undefined",  # existing stored runs
    "loss_budget_unknown",
    "entry_levels_unknown",
    "stop_basis_unknown",
    "budget_exhausted",
    "budget_below_min_quantity",
]


@dataclass(frozen=True, slots=True)
class AccountCash:
    """Confirmed orderable cash and independently observed gross buy holds."""

    orderable: Decimal | None = None
    reserved: Decimal | None = None
    settled: Decimal | None = None


@dataclass(frozen=True, slots=True)
class RiskCaps:
    symbol_remaining: Fraction | None = None
    sector_remaining: Fraction | None = None


@dataclass(frozen=True, slots=True)
class EntryLevels:
    first: Decimal
    support: Decimal
    stop: Decimal


@dataclass(frozen=True, slots=True)
class PlanLoss:
    budget: Fraction | None = None
    reserved: Fraction | None = None
    cost_bps: Decimal = Decimal(0)
    slippage_bps: int = 0

    def per_unit(self, entry: Decimal, stop: Decimal) -> Fraction:
        adverse_exit = Fraction(stop) * (1 - Fraction(self.slippage_bps, 10_000))
        fees = Fraction(entry) * Fraction(self.cost_bps) / 10_000
        return max(Fraction(), Fraction(entry) - adverse_exit + fees)


def decimal_text(value: Fraction | None) -> str | None:
    if value is None:
        return None
    with localcontext(rounding=ROUND_FLOOR):
        return str(Decimal(value.numerator) / Decimal(value.denominator))


def size_add_on(
    market: str,
    cash: AccountCash,
    caps: RiskCaps,
    levels: EntryLevels | None,
    loss: PlanLoss,
    *,
    basis_blocker: BudgetBlocker = "entry_levels_unknown",
) -> dict:
    """Reserve both legs at the first entry ceiling and the same adverse exit."""
    if levels is not None:
        if not levels.stop.is_finite() or levels.stop <= 0:
            levels = None
            basis_blocker = "stop_basis_unknown"
        elif not (
            levels.first.is_finite()
            and levels.support.is_finite()
            and levels.first >= levels.support > levels.stop
        ):
            levels = None
            basis_blocker = "entry_levels_unknown"
    per_unit = loss.per_unit(levels.first, levels.stop) if levels else None
    remaining_loss = (
        max(Fraction(), loss.budget - loss.reserved)
        if loss.budget is not None and loss.reserved is not None
        else None
    )
    loss_notional = (
        remaining_loss / per_unit * Fraction(levels.first)
        if levels is not None and per_unit and remaining_loss is not None
        else None
    )

    available = Fraction(cash.orderable) if cash.orderable is not None else None
    terms: dict[BindingConstraint, Fraction | None] = {
        "account_available_cash": available,
        "symbol_remaining_cap": caps.symbol_remaining,
        "sector_remaining_cap": caps.sector_remaining,
        "estimated_loss_budget": loss_notional,
    }
    blockers: list[BudgetBlocker] = []
    if levels is None:
        blockers.append(basis_blocker)
    if cash.reserved is None or loss.reserved is None:
        blockers.append("reservation_unknown")
    if cash.orderable is None:
        blockers.append("cash_unknown")
    if caps.symbol_remaining is None:
        blockers.append("symbol_cap_unknown")
    if caps.sector_remaining is None:
        blockers.append("sector_cap_unknown")
    if loss.budget is None:
        blockers.append("loss_budget_unknown")

    binding = []
    cap = None
    if not blockers:
        cap = min(value for value in terms.values() if value is not None)
        binding = [name for name, value in terms.items() if value == cap]
        if cap == 0:
            blockers.append("budget_exhausted")

    first = second = Fraction()
    amount = Fraction()
    if levels is not None and cap and not blockers:
        step = Fraction(1) if market in EQUITY_MARKETS else Fraction(CRYPTO_QTY_STEP)
        units = cap // (Fraction(levels.first) * step)
        # Size the entire split once. Both legs use the higher entry for the
        # risk and notional bound. Give the first leg any odd unit.
        second_units = units // 2
        if market == "upbit" and second_units * step * Fraction(levels.support) < (
            UPBIT_KRW_MIN_ORDER_KRW
        ):
            second_units = 0
        first = (units - second_units) * step
        second = second_units * step
        amount = first * Fraction(levels.first) + second * Fraction(levels.support)
        if not first or (market == "upbit" and amount < UPBIT_KRW_MIN_ORDER_KRW):
            first = second = amount = Fraction()
            blockers.append("budget_below_min_quantity")

    return {
        "amount": decimal_text(amount),
        "total_cap": decimal_text(cap),
        "binding_constraints": binding,
        "blockers": blockers,
        "settled_cash": str(cash.settled) if cash.settled is not None else None,
        "orderable_cash": str(cash.orderable) if cash.orderable is not None else None,
        "reserved_notional": str(cash.reserved) if cash.reserved is not None else None,
        "limits": {name: decimal_text(value) for name, value in terms.items()},
        "first_price": str(levels.first) if levels is not None else None,
        "first_quantity": decimal_text(first),
        "second_condition": {
            "price_at_or_below": str(levels.support),
            "requires_first_fill": True,
            "requires_unchanged_thesis": True,
        }
        if levels is not None
        else None,
        "second_quantity": decimal_text(second),
        "invalidation": str(levels.stop) if levels is not None else None,
        "estimated_loss_budget": decimal_text(loss.budget),
        "reserved_estimated_loss": decimal_text(loss.reserved),
        "estimated_loss_per_unit": decimal_text(per_unit),
        "estimated_loss": decimal_text((first + second) * (per_unit or Fraction())),
    }
