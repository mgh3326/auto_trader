"""hk 8063 — rows, quotes and the closed refusal list shared by the reduce tests.

A reduce row is built the way the producer writes it: the hk 8003 reduce rule
(``trigger_rules.reduce_rule``) gives the trigger, the order price method and its
parameters, so a drift in the rule shows up here as a different row.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from app.services.execution_intent_gateway.level_plan_source import LevelPlanRow
from app.services.level_plans import trigger_rules
from tests.services.execution_intent_gateway.level_plan_support import (
    NOW,
    plan_row,
)

#: What a reduce request adds to the refusal vocabulary (``test_level_plan_reduce``
#: exercises every one).
REDUCE_REFUSALS = frozenset(
    {
        "delivery_mode_required",
        "delivery_mode_conflict",
        "delivery_not_applicable",
        "leg_required",
        "trigger_required",
        "trigger_not_fired",
        "session_not_open",
        "sellable_unproven",
        "reduce_bounds_invalid",
    }
)

TARGET = 10_900
STOP = 9_700
#: ``ceil_tick(stop * (1 - 100 / 10000))`` on the KRX grid (9,603 up to the 10-won tick).
FLOOR = 9_610
HELD = 120
PLANNED = 100
#: 09:00 KST on the replay day.
OPEN = datetime(2026, 12, 2, 0, 0, tzinfo=UTC)


def reduce_row(**overrides: Any) -> LevelPlanRow:
    """An active kis_mock/KRX/krx_regular reduce row: target 10,900, stop 9,700."""
    # The rule's depth is the row's own quantity when it is a plain count; a row whose
    # quantity is absent or not a count keeps the default rule (it is refused elsewhere).
    given = overrides.get("quantity", PLANNED)
    planned = (
        Decimal(given)
        if isinstance(given, int | Decimal)
        and not isinstance(given, bool)
        and Decimal(given) == Decimal(given).to_integral_value()
        and Decimal(given) > 0
        else Decimal(PLANNED)
    )
    rule = trigger_rules.reduce_rule(
        market="kr",
        session="krx_regular",
        venue="KRX",
        target=Decimal(TARGET),
        stop=Decimal(STOP),
        quantity=planned,
        held_quantity=max(Decimal(HELD), planned),
    )
    values: dict[str, Any] = {
        "plan_id": 90020,
        "plan_version": 2,
        "side": "reduce",
        "rule_version": trigger_rules.RULE_VERSION,
        "trigger_kind": rule.trigger_kind,
        "trigger_params": rule.trigger_params,
        "price_method": rule.price_method,
        "price_lower": rule.price_lower,
        "price_upper": rule.price_upper,
        "price_params": rule.price_params,
        "quantity": rule.quantity,
        "stop_price": Decimal(STOP),
        "sell_target_price": Decimal(TARGET),
        "invalidation_price": Decimal(9_600),
    }
    values.update(overrides)
    return plan_row(**values)


def quote(
    bid: int | str | None,
    depth: int | str | None = None,
    *,
    at: datetime = NOW,
    session: str = "krx_regular",
    venue: str = "KRX",
) -> trigger_rules.Quote:
    return trigger_rules.Quote(
        session=session,
        venue=venue,
        observed_at=at,
        best_bid=None if bid is None else Decimal(str(bid)),
        bid_depth=None if depth is None else Decimal(str(depth)),
    )


def target_quote() -> trigger_rules.Quote:
    """The best bid at the target with the whole planned quantity resting on it."""
    return quote(TARGET, PLANNED)


def stop_quote(bid: int = 9_650) -> trigger_rules.Quote:
    return quote(bid, 10)


def opens_at_nine(_day: Any) -> datetime:
    return OPEN
