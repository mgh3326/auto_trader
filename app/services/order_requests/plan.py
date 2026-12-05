"""hk 8471 — the order one stored level plan row would make (pure).

The rows are the level-plan v2 read shape (``level_plans.service.read_plan_v2``).
Only a stored v2 row carrying the rule-bearing trigger can make an order: a buy
row is one limit buy at the plan's buy limit, a held position's reduce row is
the take-profit limit sell at its target (the stop leg is a condition, not a
resting order, so it is reported and never ordered here).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from app.services.level_plans.v2 import plain
from app.services.level_plans.vocabulary import plan_strategy
from app.services.order_requests.vocabulary import (
    ACCOUNTS,
    AccountSpec,
    OrderRequestRefused,
    cost_market,
    mock_only_remedies,
)

RATE_SOURCE = "trading_policy.order_proposals.auto_approve.round_trip_cost_bps"

#: (side, trigger kind, order price method) of the rows that can make an order.
_RULES = {
    "buy": ("buy", "ask_at_or_below", "limit_at_plan"),
    "reduce": ("sell", "bid_target_or_stop", "limit_at_bid"),
}
_WHOLE_SHARES = frozenset({"kr", "kr_nxt", "us", "us_day"})
_WHOLE_PRICE = frozenset({"kr", "kr_nxt"})


@dataclass(frozen=True, slots=True)
class PlanSnapshot:
    """One stored plan row, its market and the symbol's newest plan version."""

    market: str
    row: Mapping[str, Any]
    latest_version: int
    #: Set for an account-scoped plan set (hk 8051): only that account may take it.
    batch_account: str | None = None


@dataclass(frozen=True, slots=True)
class PlanOrder:
    plan_id: int
    plan_version: int
    batch_id: int
    scoring_run_id: str | None
    market: str
    symbol: str
    session: str
    venue: str
    plan_account_type: str
    mock_only: bool
    rule_version: str
    side: str
    leg: str
    limit_price: Decimal
    quantity: Decimal
    quote_currency: str
    expiry: datetime
    invalidation_price: Decimal | None
    stop_price: Decimal | None
    sell_target_price: Decimal | None
    batch_account: str | None = None

    @property
    def strategy(self) -> str:
        """``level_plan.<rule_version>``: the attribution of every order made."""
        return plan_strategy(self.rule_version)

    @property
    def notional(self) -> Decimal:
        return self.limit_price * self.quantity


def _decimal(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def _positive(value: object) -> Decimal | None:
    parsed = _decimal(value)
    return parsed if parsed is not None and parsed > 0 else None


def _time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.utcoffset() is not None else None


def plan_state_refusal(
    snapshot: PlanSnapshot, now: datetime
) -> OrderRequestRefused | None:
    """Why the plan row itself cannot be requested now, or ``None``."""
    row = snapshot.row
    if row.get("v2_source") != "stored":
        return OrderRequestRefused("plan_not_executable", reason="pre_v2_row")
    if row.get("state") != "active":
        return OrderRequestRefused("plan_not_active", reason=row.get("reason_code"))
    expiry = _time(row.get("expiry"))
    if expiry is None:
        return OrderRequestRefused("plan_order_incomplete", reason="expiry_missing")
    if expiry <= now:
        return OrderRequestRefused("plan_expired")
    if snapshot.latest_version > int(row["plan_version"]):
        return OrderRequestRefused("plan_superseded")
    return None


def shape_order(snapshot: PlanSnapshot) -> PlanOrder:
    """The order the row would make; refuses a row without one."""
    row = snapshot.row
    rule = _RULES.get(row.get("side") or "")
    trigger = row.get("trigger") or {}
    price = row.get("order_price") or {}
    if (
        row.get("v2_source") != "stored"
        or rule is None
        or trigger.get("kind") != rule[1]
        or price.get("method") != rule[2]
    ):
        raise OrderRequestRefused("plan_not_executable", reason="no_order_rule")
    side = rule[0]
    # buy: the plan's buy limit (the lower bound; never above the upper one).
    # reduce: the take-profit target (the upper bound).
    limit = _positive(price.get("lower_bound" if side == "buy" else "upper_bound"))
    quantity = _positive(row.get("quantity"))
    expiry = _time(row.get("expiry"))
    if limit is None or quantity is None or expiry is None:
        raise OrderRequestRefused("plan_order_incomplete")
    market = snapshot.market
    if market in _WHOLE_SHARES and quantity != quantity.to_integral_value():
        raise OrderRequestRefused("plan_order_incomplete", reason="fractional_quantity")
    if market in _WHOLE_PRICE and limit != limit.to_integral_value():
        raise OrderRequestRefused("plan_order_incomplete", reason="fractional_price")
    return PlanOrder(
        plan_id=int(row["plan_id"]),
        plan_version=int(row["plan_version"]),
        batch_id=int(row["batch_id"]),
        scoring_run_id=row.get("scoring_run_id"),
        market=market,
        symbol=row["symbol"],
        session=row["session"],
        venue=row["venue"],
        plan_account_type=row["account_type"],
        mock_only=bool(row["mock_only"]),
        rule_version=row["rule_version"],
        side=side,
        leg="entry" if side == "buy" else "take_profit",
        limit_price=limit,
        quantity=quantity,
        quote_currency=row["quote_currency"],
        expiry=expiry,
        invalidation_price=_decimal(row.get("invalidation_price")),
        stop_price=_decimal(row.get("stop_price")),
        sell_target_price=_decimal(row.get("sell_target_price")),
        batch_account=snapshot.batch_account,
    )


def check_account(
    order: PlanOrder,
    account: str,
    *,
    board_channel_enabled: bool,
    proposals_enabled: bool,
) -> AccountSpec:
    """The account's spec, or the closed refusal that blocks it."""
    spec = ACCOUNTS.get(account)
    if spec is None or order.market not in spec.markets:
        raise OrderRequestRefused("account_not_allowed_for_market", reason=order.market)
    if order.batch_account is not None and account != order.batch_account:
        raise OrderRequestRefused(
            "account_not_allowed_for_market", reason="account_plan_set"
        )
    if order.side not in spec.sides:
        raise OrderRequestRefused("plan_side_not_supported", reason=order.side)
    if spec.account_type != "live":
        return spec
    if order.mock_only:
        # ESC 755137: live eligibility is the watchlist's, never the board's.
        raise OrderRequestRefused(
            "plan_mock_only", remedies=mock_only_remedies(order.market)
        )
    if not board_channel_enabled:
        raise OrderRequestRefused("board_channel_disabled")
    if not proposals_enabled:
        raise OrderRequestRefused("order_proposals_disabled")
    return spec


def estimated_cost(order: PlanOrder) -> tuple[dict[str, str] | None, str | None]:
    """The policy round-trip cost of the order, labelled estimated."""
    try:
        from app.services.trading_policy_service import (
            load_trading_policy,
            policy_version_stamp,
        )

        policy = load_trading_policy().order_proposals.auto_approve
        bps = Decimal(str(policy.round_trip_cost_bps[cost_market(order.market)]))
        stamp = policy_version_stamp()
    except Exception:  # noqa: BLE001 - an unreadable policy is an unknown cost
        return None, "policy_unreadable"
    if not bps.is_finite() or bps < 0:
        return None, "policy_unreadable"
    return {
        "basis": "estimated",
        "round_trip_cost_bps": plain(bps),
        "amount": plain(order.notional * bps / Decimal(10_000)),
        "currency": order.quote_currency,
        "rate_source": RATE_SOURCE,
        "policy_version": str(stamp.get("version")),
        "policy_content_hash": str(stamp.get("content_hash")),
    }, None


def order_payload(order: PlanOrder) -> dict[str, Any]:
    cost, cost_reason = estimated_cost(order)
    return {
        "market": order.market,
        "symbol": order.symbol,
        "session": order.session,
        "venue": order.venue,
        "side": order.side,
        "leg": order.leg,
        "order_type": "limit",
        "limit_price": plain(order.limit_price),
        "quantity": plain(order.quantity),
        "notional": plain(order.notional),
        "quote_currency": order.quote_currency,
        "estimated_cost": cost,
        "estimated_cost_reason": cost_reason,
        "expiry": order.expiry.isoformat(),
        "invalidation_price": plain(order.invalidation_price),
        "stop_price": plain(order.stop_price),
        "sell_target_price": plain(order.sell_target_price),
        "strategy": order.strategy,
    }
