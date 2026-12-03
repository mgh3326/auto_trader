"""Held positions: one reduce row or one hold row per held symbol (hk 8024).

Pure: no database, clock, network or broker. A symbol on a scoring run's sell
board is a held position, not a candidate to buy, so it never goes through the
buy-zone rule (:func:`app.services.level_plans.rules.build_plan`). This module
decides what such a position gets, from its daily bars, the held quantity and the
operator's bounds, as exactly one of

* a **reduce row** (state ``active``, side ``reduce``, short horizon): the hk 8003
  reduce method, whose two legs are separate conditions: the **take-profit** leg
  (best bid reaches the target with depth) and the **stop** leg (best bid falls to
  the stop). A thesis break is not a price leg; it is recorded beside them;
* a **hold row** (state ``watch``, reason ``long_horizon_hold``, side ``reduce``,
  long horizon): no order, with the judgement, thesis state and next review date;
* a **watch row** (state ``watch``, side ``reduce``, short horizon): nothing can be
  said, with a closed reason (no usable bars, quantity unknown or fully reserved).

Take-profit basis. The target comes from a price already seen at the cutoff: the
nearest swing high above the last close, else the highest high of the last 20 bars
when it is above the close (a prior high). With neither, the only target left is an
ATR multiple of the close, which is no observed price and a **weak basis**. The
after-cost return is ``(target - close) / close - cost``; cost is the market's
round-trip basis points of the candidate-scoring policy (``COST_BPS``), charged in
full so the take-profit is judged as completing a round trip, and the minimum net
return is the level-plan minimum (2% equities, 1.5% crypto). A weak basis, or a net
return below the minimum, is a hold, never an order.

Long horizon. A position the operator declared long-term (``thesis_state`` given)
whose thesis is intact or unreviewed is a hold whatever the price says. A weakened
or broken thesis does not turn into an unconditional exit here (the reduce method
has price legs only); the thesis judgement and review date are recorded and the
price legs stay the only order condition. Stored theses always produce watch rows.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import ROUND_FLOOR, Decimal
from typing import TYPE_CHECKING, Any, Final

from app.services.candidate_scoring.arm_rules import COST_BPS
from app.services.level_plans import trigger_rules, v2
from app.services.level_plans.rules import (
    Plan,
    PlanRequest,
    _mock_only,
    _watch,
    atr,
    ceil_tick,
    floor_tick,
    swing_highs,
    swing_lows,
)
from app.services.level_plans.vocabulary import (
    ATR_PERIOD,
    BINANCE_MIN_NOTIONAL_USDT,
    CRYPTO_QTY_STEP,
    CRYPTO_STALE_AFTER_DAYS,
    DEFAULT_BUDGET,
    EQUITY_MARKETS,
    EQUITY_STALE_AFTER_DAYS,
    LOOKBACK_BARS,
    MIN_HISTORY_BARS,
    MIN_TARGET_RETURN_CRYPTO,
    MIN_TARGET_RETURN_EQUITY,
    QUOTE_CURRENCY,
    SUPPORT_ATR_FALLBACK,
    SYMBOL_PATTERN,
    TARGET_ATR_FALLBACK,
    UPBIT_KRW_MIN_ORDER_KRW,
)

__all__ = [
    "COST_PLAN_MARKET",
    "HeldContext",
    "HeldPlan",
    "decision_table",
    "plan_held",
]

if TYPE_CHECKING:
    from app.services.long_horizon_thesis import Thesis

#: Plan market -> the candidate-scoring market whose cost figure applies.
COST_PLAN_MARKET: Final[dict[str, str]] = {
    "kr": "kr",
    "kr_nxt": "kr",
    "us": "us",
    "us_day": "us",
    "upbit": "upbit",
    "binance": "binance",
}

#: Bars used for the prior-high basis (the latest 20 completed bars).
PRIOR_HIGH_BARS: Final = 20
#: Take-profit bases. The first two are observed prices, the last is not.
BASIS_SWING: Final = "swing_resistance"
BASIS_PRIOR_HIGH: Final = "recent_range_target"
BASIS_ATR: Final = "atr_target_fallback"
WEAK_BASES: Final = frozenset({BASIS_ATR})

#: Thesis states whose judgement is ``hold`` (``trigger_rules.judge_long_horizon``).
_HOLD_THESES: Final = frozenset({"intact", "unreviewed"})


@dataclass(frozen=True, slots=True)
class HeldContext:
    """What the producer knows about one held symbol besides its bars."""

    #: Total held quantity across the run's active accounts; ``None`` is unknown.
    held_quantity: Decimal | None
    #: Per account ``(account_ref, quantity)`` that makes up ``held_quantity``.
    account_quantities: tuple[tuple[str, Decimal], ...] = ()
    #: Open sell-order quantity for the symbol; ``None`` when the read failed.
    reserved_quantity: Decimal | None = None
    reservation_reason: str | None = None
    #: The operator-declared long-term thesis state; ``None`` = not declared.
    thesis_state: str | None = None
    session_date: date = date(1970, 1, 1)
    stored_theses: tuple[Thesis, ...] = ()


@dataclass(frozen=True, slots=True)
class HeldPlan:
    plan: Plan
    #: Stored as ``inputs["held"]``: the basis, quantity and thesis the row rests on.
    record: dict[str, Any] = field(default_factory=dict)


def _plain(value: Decimal | None) -> str | None:
    return None if value is None else format(value.normalize(), "f")


def _minimum_net_return(market: str) -> Decimal:
    return (
        MIN_TARGET_RETURN_EQUITY
        if market in EQUITY_MARKETS
        else MIN_TARGET_RETURN_CRYPTO
    )


def decision_table(market: str) -> dict[str, str]:
    """The cost and minimum return a held position's take-profit is judged by."""
    cost = COST_BPS[COST_PLAN_MARKET[market]]
    return {
        "cost_bps": _plain(cost) or "0",
        "min_net_return": _plain(_minimum_net_return(market)) or "0",
        "max_slippage_bps": str(trigger_rules.MAX_SLIPPAGE_BPS),
        "prior_high_bars": str(PRIOR_HIGH_BARS),
    }


def _budget(request: PlanRequest) -> tuple[Decimal, str]:
    """The informational budget a reduce or hold row carries (it sizes nothing)."""
    market = request.market
    if request.watchlist is not None:
        if request.budget is not None and request.budget > 0:
            return request.budget, "watchlist"
        if QUOTE_CURRENCY[market] == "KRW":
            return request.watchlist.budget_krw, "watchlist"
    return DEFAULT_BUDGET[market], "default"


def _short_watch(
    request: PlanRequest,
    reason: str,
    *,
    detail: str | None = None,
    rationale: tuple[str, ...] = (),
    record: dict[str, Any] | None = None,
    **levels: Decimal | None,
) -> HeldPlan:
    budget, source = _budget(request)
    plan = _watch(
        request,
        reason,
        rationale=rationale,
        budget=budget,
        budget_source=source,
        detail=detail,
        **levels,
    )
    plan = replace(
        plan,
        v2=v2.derive_reduce_watch(
            market=request.market,
            mock_only=plan.mock_only,
            cutoff_at=request.cutoff,
        ),
    )
    return HeldPlan(plan, {"decision": "watch", "reason": reason, **(record or {})})


def plan_held(request: PlanRequest, held: HeldContext) -> HeldPlan:
    """The row a held symbol gets. Never raises for market data; refusals are rows."""
    market = request.market
    if market not in DEFAULT_BUDGET:
        raise ValueError(f"unknown market {market!r}")
    if not re.fullmatch(SYMBOL_PATTERN[market], request.symbol):
        raise ValueError("invalid_symbol")
    if request.cutoff.utcoffset() is None or request.observed_at.utcoffset() is None:
        raise ValueError("naive_timestamp")

    quantity_record = _quantity_record(held)
    base = {"quantity": quantity_record, "table": decision_table(market)}

    if held.stored_theses:
        return _stored_thesis_watch(request, held, base)
    if held.held_quantity is None or held.held_quantity <= 0:
        return _short_watch(request, "held_quantity_unknown", record=base)
    if request.watchlist is not None and request.watchlist.allowed_side == "buy":
        # The operator allowed buys only for this symbol: no sell order is planned.
        return _short_watch(request, "watchlist_side_buy_only", record=base)
    if market == "kr_nxt" and not request.nxt_eligible:
        return _short_watch(request, "symbol_not_nxt_eligible", record=base)
    if request.halted:
        return _short_watch(request, "halted_suspect", record=base)
    if request.expires_at is None:
        return _short_watch(request, "calendar_unknown", record=base)
    if request.expires_at <= request.cutoff:
        return _short_watch(request, "expiry_passed", record=base)

    bars = tuple(bar for bar in request.bars if bar.time <= request.cutoff)
    if len(bars) < MIN_HISTORY_BARS:
        return _short_watch(request, "insufficient_history", record=base)
    stale_days = (
        EQUITY_STALE_AFTER_DAYS if market in EQUITY_MARKETS else CRYPTO_STALE_AFTER_DAYS
    )
    if (request.cutoff - bars[-1].time).days > stale_days:
        return _short_watch(request, "stale_bars", record=base)
    close = bars[-1].close
    if close <= 0:
        return _short_watch(request, "price_missing", record=base)
    window = bars[-LOOKBACK_BARS:]
    atr_value = atr(window, ATR_PERIOD)
    if atr_value is None or atr_value <= 0:
        return _short_watch(request, "insufficient_history", record=base)

    # ---- stop and invalidation (support below the close) ----------------
    rationale: list[str] = []
    lows = [level for level in swing_lows(window) if level < close]
    if lows:
        support = max(lows)
        support_basis = "swing_support"
    else:
        support = close - SUPPORT_ATR_FALLBACK * atr_value
        support_basis = "atr_support_fallback"
    rationale.append(support_basis)
    if support <= 0:
        return _short_watch(request, "price_missing", record=base)
    stop = floor_tick(market, support - atr_value / 2)
    invalidation = floor_tick(market, support - atr_value)
    if stop <= 0 or invalidation <= 0 or stop >= close:
        return _short_watch(request, "price_missing", record=base)
    rationale += ["atr_stop", "support_invalidation"]

    # ---- take-profit basis and after-cost return -------------------------
    highs = [level for level in swing_highs(window) if level > close]
    if highs:
        basis, basis_price = BASIS_SWING, min(highs)
    else:
        prior_high = max(bar.high for bar in window[-PRIOR_HIGH_BARS:])
        if prior_high > close:
            basis, basis_price = BASIS_PRIOR_HIGH, prior_high
        else:
            basis, basis_price = BASIS_ATR, close + TARGET_ATR_FALLBACK * atr_value
    rationale.append(basis)
    target = ceil_tick(market, basis_price)
    if request.watchlist is not None and request.watchlist.min_sell_price is not None:
        raised = ceil_tick(market, request.watchlist.min_sell_price)
        if raised > target:
            rationale.append("watchlist_min_sell_raised")
            target = raised
    if request.daily_plan is not None and request.daily_plan.min_sell_price is not None:
        target = max(target, ceil_tick(market, request.daily_plan.min_sell_price))
    expires_at = request.expires_at
    if request.daily_plan is not None and request.daily_plan.valid_until is not None:
        expires_at = min(expires_at, request.daily_plan.valid_until)
        if expires_at <= request.cutoff:
            return _short_watch(request, "expiry_passed", record=base)
    cost_bps = COST_BPS[COST_PLAN_MARKET[market]]
    minimum = _minimum_net_return(market)
    gross = (target - close) / close
    net = gross - cost_bps / Decimal(10_000)
    weak = basis in WEAK_BASES
    below = net < minimum

    thesis_state = held.thesis_state
    thesis = trigger_rules.judge_long_horizon(
        thesis_state=thesis_state or "unreviewed", as_of=held.session_date
    )
    levels = {
        "atr_value": atr_value,
        "support": support,
        "resistance": basis_price,
    }
    record = {
        **base,
        "take_profit": {
            "price_basis": basis,
            "basis_price": _plain(basis_price),
            "basis_known_at": bars[-1].time.isoformat(),
            "reference_close": _plain(close),
            "target_price": _plain(target),
            "gross_return": _plain(gross.quantize(Decimal("0.00000001"))),
            "cost_bps": _plain(cost_bps),
            "net_return": _plain(net.quantize(Decimal("0.00000001"))),
            "min_net_return": _plain(minimum),
            "weak_basis": weak,
            "net_below_minimum": below,
        },
        "stop": {
            "stop_price": _plain(stop),
            "support_price": _plain(support),
            "price_basis": support_basis,
            "max_slippage_bps": str(trigger_rules.MAX_SLIPPAGE_BPS),
        },
        "thesis": {
            "state": thesis.thesis_state,
            "judgement": thesis.judgement,
            "next_review_date": thesis.next_review_date.isoformat(),
            "source": "operator_declared" if thesis_state else "none_recorded",
            "note": "a thesis break is not a price leg; the order legs are "
            "take_profit and stop only",
        },
    }

    # ---- hold: weak basis, low net return, or an intact long-term thesis ----
    declared_long = thesis_state is not None
    thesis_holds = thesis.judgement == "hold"
    if thesis_holds and declared_long:
        return _hold(
            request,
            thesis_state or "unreviewed",
            held,
            "thesis_intact",
            (),
            record,
            levels,
        )
    if weak or below:
        code = "held_weak_price_basis" if weak else "held_net_return_below_minimum"
        if thesis_holds:
            return _hold(
                request,
                thesis_state or "unreviewed",
                held,
                code,
                (code,),
                record,
                levels,
            )
        # A weakened or broken thesis has no price to sell at: it is a watch row
        # that says so, not a "hold".
        return _short_watch(
            request, code, rationale=tuple(rationale), record=record, **levels
        )

    # ---- reduce ------------------------------------------------------------
    reserved = held.reserved_quantity
    unread = reserved is None
    available = held.held_quantity - (reserved or Decimal(0))
    if available <= 0:
        return _short_watch(
            request,
            "held_fully_reserved",
            rationale=tuple(rationale),
            record=record,
            **levels,
        )
    if market in EQUITY_MARKETS:
        quantity = available.to_integral_value(rounding=ROUND_FLOOR)
        if quantity < 1:
            return _short_watch(
                request,
                "budget_below_one_share",
                detail="held_quantity_below_one_unit",
                rationale=tuple(rationale),
                record=record,
                **levels,
            )
    else:
        quantity = available.quantize(CRYPTO_QTY_STEP, rounding=ROUND_FLOOR)
        floor = (
            UPBIT_KRW_MIN_ORDER_KRW if market == "upbit" else BINANCE_MIN_NOTIONAL_USDT
        )
        if quantity <= 0 or quantity * target < floor:
            return _short_watch(
                request,
                "budget_below_min_notional",
                detail="held_notional_below_minimum",
                rationale=tuple(rationale),
                record=record,
                **levels,
            )
    mock_only = _mock_only(request)
    try:
        fields = v2.derive_reduce(
            market=market,
            target=target,
            stop=stop,
            quantity=quantity,
            held_quantity=held.held_quantity,
            mock_only=mock_only,
            cutoff_at=request.cutoff,
        )
    except trigger_rules.RuleRefused as exc:
        return _short_watch(
            request,
            "held_quantity_unknown"
            if exc.reason in {"held_quantity_unknown", "quantity_exceeds_held"}
            else "price_missing",
            detail=exc.reason,
            rationale=tuple(rationale),
            record=record,
            **levels,
        )
    rationale.append("held_reduce")
    if unread:
        rationale.append("held_sell_reservation_unread")
    budget, source = _budget(request)
    record["decision"] = "reduce"
    record["reason"] = None
    record["quantity"] = {**quantity_record, "planned": _plain(quantity)}
    plan = Plan(
        market=market,
        symbol=request.symbol,
        state="active",
        reason_code=None,
        rationale_codes=tuple(dict.fromkeys(rationale)),
        quote_currency=QUOTE_CURRENCY[market],
        buy_limit_price=None,
        buy_max_price=None,
        quantity=quantity,
        notional=quantity * target,
        sell_target_price=target,
        stop_price=stop,
        invalidation_price=invalidation,
        valid_until=expires_at,
        budget=budget,
        budget_source=source,
        data_cutoff=request.cutoff,
        last_bar_at=bars[-1].time,
        mock_only=mock_only,
        atr=atr_value,
        support_price=support,
        resistance_price=basis_price,
        reason_detail=None,
        v2=fields,
    )
    return HeldPlan(plan, record)


def _stored_thesis_watch(
    request: PlanRequest, held: HeldContext, record: dict[str, Any]
) -> HeldPlan:
    last = next(
        (bar for bar in reversed(request.bars) if bar.time <= request.cutoff), None
    )
    stale_days = (
        EQUITY_STALE_AFTER_DAYS
        if request.market in EQUITY_MARKETS
        else CRYPTO_STALE_AFTER_DAYS
    )
    close = (
        last.close
        if last and last.close > 0 and (request.cutoff - last.time).days <= stale_days
        else None
    )
    reviews = []
    for thesis in held.stored_theses:
        reason = thesis.review_reason(close, held.session_date)
        state = {
            "price_invalidated": "broken",
            "non_price_invalidated": "broken",
            "thesis_intact": "intact",
        }.get(reason, "unreviewed")
        if held.thesis_state is not None:
            state = held.thesis_state
            reason = "operator_override"
        reviews.append(
            {
                "thesis_id": thesis.id,
                "account_ref": thesis.account_ref,
                "state": state,
                "reason": reason,
                "next_review_date": thesis.next_review_date.isoformat(),
            }
        )
    selected = min(
        reviews,
        key=lambda review: (
            ("broken", "weakened", "unreviewed", "intact").index(review["state"]),
            review["next_review_date"],
        ),
    )
    metadata = {
        **selected,
        "judgement": "hold" if selected["state"] == "intact" else "review",
        "source": "stored_thesis" if held.thesis_state is None else "operator_declared",
        "account_reviews": reviews,
        "note": "stored thesis review has no order trigger",
    }
    result = _hold(
        request,
        "unreviewed",
        held,
        selected["reason"],
        (),
        {**record, "thesis": metadata},
        {},
    )
    assert result.plan.v2 is not None
    fields = replace(
        result.plan.v2,
        thesis_state=selected["state"],
        judgement="hold" if metadata["judgement"] == "hold" else None,
        next_review_date=selected["next_review_date"],
    )
    held_record = (
        result.record
        if fields.judgement == "hold"
        else {**result.record, "decision": "watch"}
    )
    return replace(result, plan=replace(result.plan, v2=fields), record=held_record)


def _hold(
    request: PlanRequest,
    thesis_state: str,
    held: HeldContext,
    detail: str,
    rationale: tuple[str, ...],
    record: dict[str, Any],
    levels: dict[str, Decimal],
) -> HeldPlan:
    budget, source = _budget(request)
    plan = _watch(
        request,
        "long_horizon_hold",
        rationale=rationale,
        budget=budget,
        budget_source=source,
        detail=detail,
        **levels,
    )
    fields = v2.derive_long_hold(
        market=request.market,
        thesis_state=thesis_state,
        cutoff_at=request.cutoff,
        session_date=held.session_date,
        mock_only=plan.mock_only,
    )
    plan = replace(plan, v2=fields)
    return HeldPlan(plan, {**record, "decision": "hold", "reason": detail})


def _quantity_record(held: HeldContext) -> dict[str, Any]:
    return {
        "held": _plain(held.held_quantity),
        "accounts": [
            {"account_ref": ref, "quantity": _plain(quantity)}
            for ref, quantity in held.account_quantities
        ],
        "reserved_sell": _plain(held.reserved_quantity),
        "reservation_state": "known"
        if held.reserved_quantity is not None
        else "unknown",
        "reservation_reason": held.reservation_reason,
        "planned": None,
    }
