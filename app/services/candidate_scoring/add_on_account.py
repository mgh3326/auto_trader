"""What an Upbit add-on would do to the account (hk 8467).

Pure and storage-label only: nothing here places, approves or sizes an order, or
changes a score, weight or cap. Fills of any kind are never read; the quote
check rests on a stored order book alone.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Any, Literal

from app.services.candidate_scoring.add_on_budget import decimal_text
from app.services.candidate_scoring.arm_rules import COST_BPS
from app.services.level_plans.vocabulary import CRYPTO_STALE_AFTER_DAYS

# ESC 754326: one coin counts as one cluster. The value itself is unchanged.
WEIGHT_CAP_SOURCE = "portfolio.sector_cluster_cap_pct"
SELL_THRESHOLD = Fraction(1, 2)
_BAD_CASH = frozenset(
    {"invalid_broker_balance", "duplicate_cash", "cash_duplicate_currency"}
)
_UNUSABLE_BID = frozenset({"stale_book", "book_unavailable"})

AddOnStatus = Literal[
    "ready", "wait_quote_check", "held_by_weight", "blocked_by_conflict"
]
AddOnPlanReason = Literal["no_add_on_plan", "plan_levels_unknown"]
AddOnEffectReason = Literal[
    "no_add_on_plan",
    "plan_levels_unknown",
    "cash_unknown",
    "cash_stale",
    "holding_price_missing",
    "insufficient_cash",
    "mark_at_or_below_invalidation",
]
# Why a row has no status: some input of the account effect is unknown.
AddOnStatusReason = Literal[AddOnEffectReason, "weight_cap_unknown"]
AddOnQuoteReason = Literal["no_stored_book", "book_not_executable"]
AddOnSignalCode = Literal[
    "add_on_ranked",
    "level_plan_buy",
    "sell_board_reduce",
    "mechanical_loss_cut",
    "plan_stop_breached",
]


@dataclass(frozen=True, slots=True)
class BuyPlan:
    """Latest live buy level plan; ``entry`` is its price ceiling."""

    entry: Decimal | None
    quantity: Decimal | None
    invalidation: Decimal | None


@dataclass(frozen=True, slots=True)
class StoredBook:
    executable: bool
    reasons: tuple[str, ...]
    best_bid: Decimal | None
    received_at: datetime


@dataclass(frozen=True, slots=True)
class LossCut:
    mode: str
    session: date
    stop_price: Decimal
    evaluated_at: datetime


@dataclass(frozen=True, slots=True)
class AccountState:
    observed_at: datetime
    quantities: Mapping[str, Decimal]
    cash: Mapping[str, object]
    reasons: Sequence[str]


def _positive(value: Decimal | None) -> bool:
    return value is not None and value.is_finite() and value > 0


def _krw_cash(
    account: AccountState, cutoff: datetime
) -> tuple[Fraction | None, str | None]:
    if cutoff - account.observed_at > timedelta(days=CRYPTO_STALE_AFTER_DAYS):
        return None, "cash_stale"
    if _BAD_CASH.intersection(account.reasons):
        return None, "cash_unknown"
    try:
        amount = Decimal(str(account.cash.get("KRW")))
    except InvalidOperation:
        return None, "cash_unknown"
    if not amount.is_finite() or amount < 0:
        return None, "cash_unknown"
    return Fraction(amount), None


def _effect(
    symbol: str,
    account: AccountState,
    cutoff: datetime,
    mark: Decimal,
    marks: Mapping[str, Decimal | None],
    plan: BuyPlan | None,
    plan_reason: str | None,
) -> tuple[dict[str, Any], Fraction | None]:
    cash, cash_reason = _krw_cash(account, cutoff)
    cost_rate = Fraction(COST_BPS["upbit"]) / 10_000
    held = Fraction(account.quantities[symbol])
    unpriced = sorted(
        key for key in account.quantities if not _positive(marks.get(key))
    )
    valued = None
    if not unpriced:
        valued = sum(
            (
                Fraction(quantity) * Fraction(marks[key])
                for key, quantity in account.quantities.items()
            ),
            Fraction(),
        )
    before_reason = cash_reason or ("holding_price_missing" if unpriced else None)
    weight_before = None
    if before_reason is None:
        weight_before = held * Fraction(mark) * 100 / (cash + valued)

    cash_after = weight_after = loss = None
    after_cash_reason = cash_reason or plan_reason
    after_weight_reason = before_reason or plan_reason
    loss_reason = plan_reason
    if plan_reason is None:
        added = Fraction(plan.quantity)
        notional = added * Fraction(plan.entry)
        if cash is not None:
            cash_after = cash - notional * (1 + cost_rate)
            if cash_after < 0:
                after_cash_reason = "insufficient_cash"
                after_weight_reason = after_weight_reason or "insufficient_cash"
        if after_weight_reason is None:
            position = (held + added) * Fraction(mark)
            weight_after = (
                position * 100 / (cash_after + valued + added * Fraction(mark))
            )
        if loss_reason is None:
            if mark <= plan.invalidation:
                loss_reason = "mark_at_or_below_invalidation"
            else:
                units = held + added
                loss = units * (Fraction(mark) - Fraction(plan.invalidation))
                loss += units * Fraction(mark) * cost_rate
    return {
        "weight_before_pct": decimal_text(weight_before),
        "weight_before_reason": before_reason,
        "weight_after_pct": decimal_text(weight_after),
        "weight_after_reason": after_weight_reason,
        "cash_before": decimal_text(cash),
        "cash_before_reason": cash_reason,
        "cash_after": decimal_text(cash_after),
        "cash_after_reason": after_cash_reason,
        "invalidation_loss": decimal_text(loss),
        "invalidation_loss_reason": loss_reason,
        "unpriced_holdings": unpriced,
    }, weight_before


def _exit_signals(
    sell_row: Mapping[str, Any] | None,
    mark: Decimal,
    loss_cut: LossCut | None,
    book: StoredBook | None,
    stop_levels: Mapping[str, Decimal],
) -> list[dict[str, Any]]:
    signals: list[dict[str, Any]] = []
    if (
        sell_row is not None
        and sell_row.get("rank") is not None
        and sell_row.get("reduce_basis") is not None
        and Fraction(sell_row["reduce_basis"]) > SELL_THRESHOLD
    ):
        signals.append(
            {
                "code": "sell_board_reduce",
                "values": {
                    "rank": str(sell_row["rank"]),
                    "reduce_basis": str(sell_row["reduce_basis"]),
                    "threshold": str(SELL_THRESHOLD),
                },
            }
        )
    if loss_cut is not None and loss_cut.stop_price > mark:
        signals.append(
            {
                "code": "mechanical_loss_cut",
                "values": {
                    "mode": loss_cut.mode,
                    "session": loss_cut.session.isoformat(),
                    "stop_price": str(loss_cut.stop_price),
                    "run_price": str(mark),
                    "evaluated_at": loss_cut.evaluated_at.isoformat(),
                },
            }
        )
    if (
        book is not None
        and _positive(book.best_bid)
        and not _UNUSABLE_BID.intersection(book.reasons)
    ):
        signals.extend(
            {
                "code": "plan_stop_breached",
                "values": {
                    "plan": source,
                    "level": str(level),
                    "best_bid": str(book.best_bid),
                    "book_received_at": book.received_at.isoformat(),
                },
            }
            for source, level in sorted(stop_levels.items())
            if book.best_bid <= level
        )
    return signals


def build_add_on_plan(
    symbol: str,
    cutoff: datetime,
    *,
    add_row: Mapping[str, Any],
    sell_row: Mapping[str, Any] | None,
    mark: Decimal,
    marks: Mapping[str, Decimal | None],
    accounts: Mapping[str, AccountState],
    plan: BuyPlan | None,
    stop_levels: Mapping[str, Decimal],
    cap_pct: Decimal | None,
    book: StoredBook | None,
    loss_cut: LossCut | None,
) -> dict[str, Any]:
    """Build the stored block. Unknown inputs stay null with a reason."""
    plan_reason = None
    if plan is None:
        plan_reason = "no_add_on_plan"
    elif not all(map(_positive, (plan.entry, plan.quantity, plan.invalidation))) or (
        plan.invalidation >= plan.entry
    ):
        plan_reason = "plan_levels_unknown"
    effects: dict[str, dict[str, Any]] = {}
    over_cap = False
    unknown = plan_reason
    for ref, account in sorted(accounts.items()):
        effect, weight = _effect(
            symbol, account, cutoff, mark, marks, plan, plan_reason
        )
        effects[ref] = effect
        if weight is not None and cap_pct is not None and weight > Fraction(cap_pct):
            over_cap = True
        unknown = unknown or next(
            (
                effect[key]
                for key in (
                    "cash_before_reason",
                    "weight_before_reason",
                    "cash_after_reason",
                    "weight_after_reason",
                    "invalidation_loss_reason",
                )
                if effect[key] is not None
            ),
            None,
        )
    if cap_pct is None:
        unknown = unknown or "weight_cap_unknown"

    verified = book is not None and book.executable and not book.reasons
    exits = _exit_signals(sell_row, mark, loss_cut, book, stop_levels)
    add_side = [
        {
            "code": "add_on_ranked",
            "values": {
                "rank": str(add_row["rank"]),
                "buy_strength": str(add_row["buy_strength"]),
            },
        }
    ]
    if plan_reason is None:
        add_side.append(
            {
                "code": "level_plan_buy",
                "values": {
                    "entry_price": str(plan.entry),
                    "quantity": str(plan.quantity),
                    "invalidation_price": str(plan.invalidation),
                },
            }
        )
    if exits:
        status = "blocked_by_conflict"
    elif over_cap:
        status = "held_by_weight"
    elif unknown:
        status = None
    elif not verified:
        status = "wait_quote_check"
    else:
        status = "ready"
    usable = plan_reason is None
    return {
        "status": status,
        "status_reason": unknown if status is None else None,
        "quote_currency": "KRW",
        "cost_bps": str(COST_BPS["upbit"]),
        "plan": {
            "source": "level_plan_buy",
            "entry_price": str(plan.entry) if usable else None,
            "quantity": str(plan.quantity) if usable else None,
            "invalidation_price": str(plan.invalidation) if usable else None,
            "reason": plan_reason,
        },
        "weight_cap": {
            "limit_pct": str(cap_pct) if cap_pct is not None else None,
            "source": WEIGHT_CAP_SOURCE,
            "reason": None if cap_pct is not None else "weight_cap_unknown",
        },
        "accounts": effects,
        "quote_check": {
            "state": "verified" if verified else "unverified",
            "reason": None
            if verified
            else "no_stored_book"
            if book is None
            else "book_not_executable",
            "book_received_at": book.received_at.isoformat() if book else None,
            "best_bid": str(book.best_bid)
            if book and book.best_bid is not None
            else None,
            "book_reasons": list(book.reasons) if book else [],
        },
        "conflict": {"add": add_side, "exit": exits} if exits else None,
    }
