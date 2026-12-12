"""Plan v2 rule: one buy method, one reduce method (hk 8003).

Pure: no database, clock, network or broker. It states *when* a stored level plan
may start an order (the trigger, compared with a book quote) and *at what price*
the order is placed (the order price method), and it evaluates both against one
quote so the rule can be tested row by row. Fillwire and the E1 issuer read the
stored fields; this module is the single definition of what those fields mean.

The two methods (direction: hk:doc decision/2026-12-02/score-plan-trigger-retro-loop
§2c):

* **buy** (side ``buy``, short horizon). Trigger ``ask_at_or_below``: the best ask
  is at or below the plan buy limit. Order: a limit at the plan buy limit, never
  above ``buy_max_price`` (never chase). Quantity is the plan quantity.
* **reduce** (side ``reduce``, a held symbol of the sell board). Trigger
  ``bid_target_or_stop``: the best bid is at or above the target with the size at
  the best bid (``min_bid_depth``) covering the whole quantity, or the best bid is at or below the stop (protective, no
  depth needed). Order: a limit at the best bid clamped into
  ``[floor, target]`` where ``floor`` is the stop less the plan's maximum
  slippage (``ceil_tick(stop * (1 - max_slippage_bps / 10000))``). The protective
  order therefore never sells more than that below the stop; a bid below the floor
  is not chased, the limit rests at the floor. Quantity never exceeds the held
  quantity.

A quote may start an order only when it is from the plan's session and venue and
not older than the plan's maximum quote age; the rule is written into the
trigger params, so a consumer reads it from the plan rather than assuming it.

The long horizon is judged apart from the short-term target: reaching the target
is a trigger leg of the short reduce row and says nothing about the thesis;
only the thesis state decides ``hold`` / ``reduce`` / ``exit``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Final, Literal

from app.services.level_plans.rules import ceil_tick

if TYPE_CHECKING:
    from app.services.brokers.binance.public_daily import SpotGrid


__all__ = [
    "BUY_PRICE_METHOD",
    "BUY_TRIGGER_KIND",
    "QUOTE_MAX_AGE_SECONDS",
    "REDUCE_PRICE_METHOD",
    "REDUCE_TRIGGER_KIND",
    "RULE_VERSION",
    "Decision",
    "LongHorizon",
    "OrderRule",
    "Quote",
    "RuleRefused",
    "buy_rule",
    "evaluate",
    "judge_long_horizon",
    "reduce_rule",
]

#: Row-level rule version of the v2 buy/reduce rules. The batch keeps
#: ``level-plan-v1``: the level numbers (limit, max, target, stop) are unchanged.
RULE_VERSION: Final = "level-plan-v2-rule-1"

BUY_TRIGGER_KIND: Final = "ask_at_or_below"
REDUCE_TRIGGER_KIND: Final = "bid_target_or_stop"
BUY_PRICE_METHOD: Final = "limit_at_plan"
REDUCE_PRICE_METHOD: Final = "limit_at_bid"

#: A quote older than this at evaluation time never starts an order. Five seconds
#: is the book freshness the E1 autonomous gate (``BOOK_MAX_AGE``) and the
#: mandate ask check (``ASK_MAX_AGE``) already use; a test keeps it equal to the
#: E1 value. It is written into every trigger so consumers read it from the plan.
QUOTE_MAX_AGE_SECONDS: Final = 5

#: How far below the stop a protective order may be priced, in basis points of the
#: stop. An initial value (operator-adjustable by a new rule version): 100 bp keeps
#: the order marketable through ordinary stop-run noise yet bounds a gap loss at
#: 1% beyond the stop. Stored with every reduce row (``price_params``).
MAX_SLIPPAGE_BPS: Final = 100

#: Days until the next long-horizon review, by thesis state (a broken thesis is
#: looked at the next day, a weakened or unreviewed one in a week).
REVIEW_DAYS: Final[dict[str, int]] = {
    "intact": 14,
    "unreviewed": 7,
    "weakened": 7,
    "broken": 1,
}

Judgement = Literal["hold", "reduce", "exit"]
#: Thesis state -> long-horizon judgement. The short-term target is deliberately
#: not an input.
_JUDGEMENT: Final[dict[str, Judgement]] = {
    "intact": "hold",
    "unreviewed": "hold",
    "weakened": "reduce",
    "broken": "exit",
}


class RuleRefused(ValueError):
    """A plan cannot be expressed under the rule; ``reason`` is a closed code."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class OrderRule:
    """Trigger and order price of one plan row, as stored."""

    trigger_kind: str
    trigger_params: dict[str, str]
    price_method: str
    price_lower: Decimal
    price_upper: Decimal
    quantity: Decimal
    #: Parameters of the order price method, as strings. ``None`` when the method
    #: needs none (the buy limit); the reduce method stores the stop and the
    #: slippage bound its lower bound was built from.
    price_params: dict[str, str] | None = None


def _plain(value: Decimal) -> str:
    return format(value.normalize(), "f")


def _common(session: str, venue: str) -> dict[str, str]:
    return {
        "session": session,
        "venue": venue,
        "max_quote_age_seconds": str(QUOTE_MAX_AGE_SECONDS),
    }


def buy_rule(
    *,
    session: str,
    venue: str,
    buy_limit: Decimal,
    buy_max: Decimal,
    quantity: Decimal,
) -> OrderRule:
    """The one buy method: best ask <= buy limit; limit order at the buy limit."""
    if not (0 < buy_limit <= buy_max):
        raise RuleRefused("buy_bounds_invalid")
    if quantity <= 0:
        raise RuleRefused("quantity_not_positive")
    return OrderRule(
        trigger_kind=BUY_TRIGGER_KIND,
        trigger_params={
            "quote_field": "best_ask",
            "comparison": "lte",
            "price": _plain(buy_limit),
            **_common(session, venue),
        },
        price_method=BUY_PRICE_METHOD,
        price_lower=buy_limit,
        price_upper=buy_max,
        quantity=quantity,
    )


def reduce_rule(
    *,
    market: str,
    session: str,
    venue: str,
    target: Decimal,
    stop: Decimal,
    quantity: Decimal,
    held_quantity: Decimal | None,
    spot_grid: SpotGrid | None = None,
    max_slippage_bps: int = MAX_SLIPPAGE_BPS,
) -> OrderRule:
    """The one reduce method: bid reaches the target with depth, or falls to the stop.

    ``held_quantity`` must be proven by the caller; ``None`` (unknown, partial or
    stale holdings) refuses the row instead of guessing a size.
    """
    if not (0 < stop < target):
        raise RuleRefused("reduce_bounds_invalid")
    if quantity <= 0:
        raise RuleRefused("quantity_not_positive")
    if held_quantity is None:
        raise RuleRefused("held_quantity_unknown")
    if quantity > held_quantity:
        raise RuleRefused("quantity_exceeds_held")
    if not 0 <= max_slippage_bps < 10000:
        raise RuleRefused("max_slippage_invalid")
    # Rounded up to the venue tick (an order price must sit on the tick grid); the
    # stop is already on the grid, so the floor never exceeds it.
    floor = ceil_tick(
        market, stop * (1 - Decimal(max_slippage_bps) / 10000), grid=spot_grid
    )
    return OrderRule(
        trigger_kind=REDUCE_TRIGGER_KIND,
        trigger_params={
            "quote_field": "best_bid",
            "target_price": _plain(target),
            "stop_price": _plain(stop),
            "min_bid_depth": _plain(quantity),
            **_common(session, venue),
        },
        price_method=REDUCE_PRICE_METHOD,
        price_lower=floor,
        price_upper=target,
        quantity=quantity,
        price_params={
            "stop_price": _plain(stop),
            "max_slippage_bps": str(max_slippage_bps),
        },
    )


@dataclass(frozen=True, slots=True)
class Quote:
    """One book quote as a consumer saw it."""

    session: str
    venue: str
    observed_at: datetime | None
    best_bid: Decimal | None = None
    best_ask: Decimal | None = None
    #: Quantity resting at the best bid price (top of book), in the plan's
    #: quantity unit; not the cumulative size of lower levels.
    bid_depth: Decimal | None = None


Action = Literal["fire", "wait", "refuse"]
Leg = Literal["entry", "target", "stop"]


@dataclass(frozen=True, slots=True)
class Decision:
    action: Action
    reason: str
    leg: Leg | None = None
    order_price: Decimal | None = None


def _refuse(reason: str) -> Decision:
    return Decision("refuse", reason)


def evaluate(
    *,
    trigger_kind: str,
    trigger_params: dict[str, str],
    price_lower: Decimal,
    price_upper: Decimal,
    quote: Quote,
    now: datetime,
) -> Decision:
    """Does ``quote`` start this plan's order, and at what limit price?

    A quote from another session or venue, an unstamped or future quote and one
    older than the plan's maximum age are refused before any price is read.
    """
    if quote.session != trigger_params.get("session"):
        return _refuse("quote_other_session")
    if quote.venue != trigger_params.get("venue"):
        return _refuse("quote_other_venue")
    observed = quote.observed_at
    if observed is None or observed.utcoffset() is None or now.utcoffset() is None:
        return _refuse("quote_time_unknown")
    try:
        max_age = timedelta(seconds=int(trigger_params["max_quote_age_seconds"]))
    except (KeyError, ValueError):
        return _refuse("max_quote_age_unknown")
    age = now - observed
    if age < timedelta(0):
        return _refuse("quote_from_future")
    if age > max_age:
        return _refuse("quote_stale")

    if trigger_kind == BUY_TRIGGER_KIND:
        return _evaluate_buy(trigger_params, price_lower, price_upper, quote)
    if trigger_kind == REDUCE_TRIGGER_KIND:
        return _evaluate_reduce(trigger_params, price_lower, price_upper, quote)
    return _refuse("trigger_kind_unsupported")


def _evaluate_buy(
    params: dict[str, str], lower: Decimal, upper: Decimal, quote: Quote
) -> Decision:
    ask = quote.best_ask
    if ask is None or ask <= 0:
        return _refuse("best_ask_missing")
    if ask > Decimal(params["price"]):
        return Decision("wait", "ask_above_buy_limit")
    # Limit at the plan buy limit; the upper bound is the never-chase ceiling.
    return Decision("fire", "ask_at_or_below_buy_limit", "entry", min(lower, upper))


def _evaluate_reduce(
    params: dict[str, str], lower: Decimal, upper: Decimal, quote: Quote
) -> Decision:
    bid = quote.best_bid
    if bid is None or bid <= 0:
        return _refuse("best_bid_missing")
    stop = Decimal(params["stop_price"])
    target = Decimal(params["target_price"])
    # The protective leg comes first and needs no depth. A bid between the floor and
    # the stop is sold into at the bid; a bid below the floor is clamped up to the
    # floor, so the order rests there and may not fill: the rule never invents a
    # sell-through price below the plan's own slippage bound.
    if bid <= stop:
        return Decision(
            "fire", "bid_at_or_below_stop", "stop", _clamp(bid, lower, upper)
        )
    if bid >= target:
        depth = quote.bid_depth
        if depth is None:
            return _refuse("bid_depth_unknown")
        if depth < Decimal(params["min_bid_depth"]):
            return Decision("wait", "bid_depth_below_quantity")
        return Decision(
            "fire", "bid_at_or_above_target", "target", _clamp(bid, lower, upper)
        )
    return Decision("wait", "bid_between_stop_and_target")


def _clamp(value: Decimal, lower: Decimal, upper: Decimal) -> Decimal:
    return min(max(value, lower), upper)


@dataclass(frozen=True, slots=True)
class LongHorizon:
    """Long-horizon judgement of a held position."""

    judgement: Judgement
    thesis_state: str
    next_review_date: date


def judge_long_horizon(*, thesis_state: str, as_of: date) -> LongHorizon:
    """Judgement and review date from the thesis state only.

    Whether the short-term target was reached is not an argument: it is recorded
    on the short-horizon reduce row (leg ``target``) and never counts as a thesis
    break. ``hold`` is a valid result and has no order.
    """
    judgement = _JUDGEMENT.get(thesis_state)
    if judgement is None:
        raise RuleRefused("thesis_state_unknown")
    return LongHorizon(
        judgement=judgement,
        thesis_state=thesis_state,
        next_review_date=as_of + timedelta(days=REVIEW_DAYS[thesis_state]),
    )
