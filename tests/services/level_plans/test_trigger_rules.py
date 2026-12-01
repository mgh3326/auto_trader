"""hk 8003 — the v2 buy and reduce rules, row by row (no database, no clock)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D

import pytest

from app.services.execution_intent_gateway import autonomous_decisions
from app.services.level_plans import trigger_rules as rules

pytestmark = [pytest.mark.unit]

NOW = datetime(2026, 12, 2, 1, 30, tzinfo=UTC)
SESSION = "krx_regular"
VENUE = "KRX"

BUY = rules.buy_rule(
    session=SESSION,
    venue=VENUE,
    buy_limit=D("10000"),
    buy_max=D("10200"),
    quantity=D("150"),
)
REDUCE = rules.reduce_rule(
    market="kr",
    session=SESSION,
    venue=VENUE,
    target=D("10900"),
    stop=D("9500"),
    quantity=D("100"),
    held_quantity=D("120"),
)


def _quote(**overrides) -> rules.Quote:
    base = {
        "session": SESSION,
        "venue": VENUE,
        "observed_at": NOW - timedelta(seconds=1),
        "best_bid": D("10000"),
        "best_ask": D("10010"),
        "bid_depth": D("500"),
    }
    base.update(overrides)
    return rules.Quote(**base)


def _run(rule: rules.OrderRule, quote: rules.Quote, now: datetime = NOW):
    return rules.evaluate(
        trigger_kind=rule.trigger_kind,
        trigger_params=rule.trigger_params,
        price_lower=rule.price_lower,
        price_upper=rule.price_upper,
        quote=quote,
        now=now,
    )


# --- the stored rule --------------------------------------------------------


def test_the_buy_rule_is_stored_as_ask_trigger_and_limit_at_the_plan() -> None:
    assert BUY.trigger_kind == "ask_at_or_below"
    assert BUY.trigger_params == {
        "quote_field": "best_ask",
        "comparison": "lte",
        "price": "10000",
        "session": "krx_regular",
        "venue": "KRX",
        "max_quote_age_seconds": "5",
    }
    assert BUY.price_method == "limit_at_plan"
    assert (BUY.price_lower, BUY.price_upper) == (D("10000"), D("10200"))
    assert BUY.quantity == D("150")


def test_the_reduce_rule_is_stored_with_both_legs_and_the_depth_minimum() -> None:
    assert REDUCE.trigger_kind == "bid_target_or_stop"
    assert REDUCE.trigger_params == {
        "quote_field": "best_bid",
        "target_price": "10900",
        "stop_price": "9500",
        "min_bid_depth": "100",
        "session": "krx_regular",
        "venue": "KRX",
        "max_quote_age_seconds": "5",
    }
    assert REDUCE.price_method == "limit_at_bid"
    # floor = ceil_tick(9500 * (1 - 100/10000)) = ceil_tick(9405) on the KRX grid
    assert (REDUCE.price_lower, REDUCE.price_upper) == (D("9410"), D("10900"))
    assert REDUCE.price_params == {"stop_price": "9500", "max_slippage_bps": "100"}
    assert BUY.price_params is None


@pytest.mark.parametrize(
    ("bps", "floor"),
    [(0, "9500"), (50, "9460"), (100, "9410"), (250, "9270")],
)
def test_the_protective_floor_is_the_stop_less_the_slippage_bound(bps, floor) -> None:
    rule = rules.reduce_rule(
        market="kr",
        session=SESSION,
        venue=VENUE,
        target=D("10900"),
        stop=D("9500"),
        quantity=D("100"),
        held_quantity=D("100"),
        max_slippage_bps=bps,
    )
    assert rule.price_lower == D(floor)
    assert rule.price_lower <= D("9500")
    assert rule.price_params["max_slippage_bps"] == str(bps)


@pytest.mark.parametrize("bps", [-1, 10000])
def test_a_slippage_bound_outside_zero_to_one_hundred_percent_is_refused(bps) -> None:
    with pytest.raises(rules.RuleRefused) as caught:
        rules.reduce_rule(
            market="kr",
            session=SESSION,
            venue=VENUE,
            target=D("10900"),
            stop=D("9500"),
            quantity=D("1"),
            held_quantity=D("1"),
            max_slippage_bps=bps,
        )
    assert caught.value.reason == "max_slippage_invalid"


def test_the_quote_age_is_the_one_the_e1_gate_uses() -> None:
    assert (
        timedelta(seconds=rules.QUOTE_MAX_AGE_SECONDS)
        == autonomous_decisions.BOOK_MAX_AGE
    )


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"buy_limit": D("10300")}, "buy_bounds_invalid"),
        ({"buy_limit": D("0")}, "buy_bounds_invalid"),
        ({"quantity": D("0")}, "quantity_not_positive"),
    ],
)
def test_a_malformed_buy_plan_is_refused(kwargs, reason) -> None:
    base = {
        "session": SESSION,
        "venue": VENUE,
        "buy_limit": D("10000"),
        "buy_max": D("10200"),
        "quantity": D("150"),
    }
    with pytest.raises(rules.RuleRefused) as caught:
        rules.buy_rule(**{**base, **kwargs})
    assert caught.value.reason == reason


@pytest.mark.parametrize(
    ("kwargs", "reason"),
    [
        ({"held_quantity": None}, "held_quantity_unknown"),
        ({"held_quantity": D("99")}, "quantity_exceeds_held"),
        ({"stop": D("10900")}, "reduce_bounds_invalid"),
        ({"stop": D("0")}, "reduce_bounds_invalid"),
        ({"quantity": D("0")}, "quantity_not_positive"),
    ],
)
def test_a_reduce_plan_needs_a_proven_held_quantity_and_sane_bounds(
    kwargs, reason
) -> None:
    base = {
        "market": "kr",
        "session": SESSION,
        "venue": VENUE,
        "target": D("10900"),
        "stop": D("9500"),
        "quantity": D("100"),
        "held_quantity": D("120"),
    }
    with pytest.raises(rules.RuleRefused) as caught:
        rules.reduce_rule(**{**base, **kwargs})
    assert caught.value.reason == reason


def test_a_reduce_of_exactly_the_held_quantity_is_allowed() -> None:
    rule = rules.reduce_rule(
        market="kr",
        session=SESSION,
        venue=VENUE,
        target=D("10900"),
        stop=D("9500"),
        quantity=D("120"),
        held_quantity=D("120"),
    )
    assert rule.quantity == D("120")


# --- buy trigger and price (decision table) ----------------------------------


@pytest.mark.parametrize(
    ("ask", "action", "reason", "price"),
    [
        (D("10010"), "wait", "ask_above_buy_limit", None),
        (D("10001"), "wait", "ask_above_buy_limit", None),
        (D("10000"), "fire", "ask_at_or_below_buy_limit", D("10000")),
        (D("9990"), "fire", "ask_at_or_below_buy_limit", D("10000")),
        (D("9000"), "fire", "ask_at_or_below_buy_limit", D("10000")),
        (None, "refuse", "best_ask_missing", None),
        (D("0"), "refuse", "best_ask_missing", None),
    ],
)
def test_buy_triggers_on_the_best_ask_and_orders_at_the_plan_limit(
    ask, action, reason, price
) -> None:
    decision = _run(BUY, _quote(best_ask=ask))
    assert (decision.action, decision.reason, decision.order_price) == (
        action,
        reason,
        price,
    )
    if action == "fire":
        assert decision.leg == "entry"
        # never chase: the order price is at most the plan's upper bound
        assert decision.order_price <= BUY.price_upper


def test_the_bid_never_triggers_a_buy() -> None:
    decision = _run(BUY, _quote(best_bid=D("1"), best_ask=D("10010")))
    assert decision.action == "wait"


# --- reduce trigger and price (decision table) -------------------------------


@pytest.mark.parametrize(
    ("bid", "depth", "action", "reason", "leg", "price"),
    [
        # between the legs: nothing happens
        (D("10000"), D("500"), "wait", "bid_between_stop_and_target", None, None),
        (D("10899"), D("500"), "wait", "bid_between_stop_and_target", None, None),
        # target leg: bid at/above the target with depth for the whole quantity
        (D("10900"), D("100"), "fire", "bid_at_or_above_target", "target", D("10900")),
        # a bid above the target is clamped to the target (marketable sell limit)
        (D("11000"), D("500"), "fire", "bid_at_or_above_target", "target", D("10900")),
        # target reached but not enough depth: wait, do not fire a partial exit
        (D("10900"), D("99"), "wait", "bid_depth_below_quantity", None, None),
        # depth unknown at the target: refuse rather than guess
        (D("10900"), None, "refuse", "bid_depth_unknown", None, None),
        # stop leg: protective, needs no depth; sold at the bid
        (D("9500"), None, "fire", "bid_at_or_below_stop", "stop", D("9500")),
        (D("9501"), D("1"), "wait", "bid_between_stop_and_target", None, None),
        (D("9450"), D("1"), "fire", "bid_at_or_below_stop", "stop", D("9450")),
        (D("9410"), D("1"), "fire", "bid_at_or_below_stop", "stop", D("9410")),
        # gap below the floor (stop - 1%): not chased; the limit rests at the floor
        (D("9409"), D("1"), "fire", "bid_at_or_below_stop", "stop", D("9410")),
        (D("9000"), D("1"), "fire", "bid_at_or_below_stop", "stop", D("9410")),
        # no bid at all
        (None, D("500"), "refuse", "best_bid_missing", None, None),
    ],
)
def test_reduce_triggers_on_the_best_bid_target_with_depth_or_the_stop(
    bid, depth, action, reason, leg, price
) -> None:
    decision = _run(REDUCE, _quote(best_bid=bid, bid_depth=depth))
    assert (decision.action, decision.reason, decision.leg, decision.order_price) == (
        action,
        reason,
        leg,
        price,
    )
    if decision.order_price is not None:
        assert REDUCE.price_lower <= decision.order_price <= REDUCE.price_upper


def test_the_ask_never_triggers_a_reduce() -> None:
    decision = _run(REDUCE, _quote(best_bid=D("10000"), best_ask=D("99999")))
    assert decision.action == "wait"


# --- a quote is valid only from the plan's session and venue, and fresh -------


@pytest.mark.parametrize("rule", [BUY, REDUCE], ids=["buy", "reduce"])
@pytest.mark.parametrize(
    ("quote_change", "reason"),
    [
        ({"session": "nxt_after"}, "quote_other_session"),
        ({"session": "us_regular"}, "quote_other_session"),
        ({"venue": "NXT"}, "quote_other_venue"),
        ({"observed_at": None}, "quote_time_unknown"),
        ({"observed_at": datetime(2026, 12, 2, 1, 29, 59)}, "quote_time_unknown"),
        ({"observed_at": NOW - timedelta(seconds=6)}, "quote_stale"),
        ({"observed_at": NOW - timedelta(hours=3)}, "quote_stale"),
        ({"observed_at": NOW + timedelta(seconds=1)}, "quote_from_future"),
    ],
)
def test_a_quote_from_elsewhere_or_too_old_never_triggers(
    rule, quote_change, reason
) -> None:
    # The prices would fire both rules: ask below the limit, bid at the target.
    quote = _quote(best_ask=D("9000"), best_bid=D("11000"), **quote_change)
    decision = _run(rule, quote)
    assert (decision.action, decision.reason) == ("refuse", reason)
    assert decision.order_price is None


@pytest.mark.parametrize("age", [0, 1, 4, 5])
def test_a_quote_up_to_the_maximum_age_counts(age) -> None:
    quote = _quote(best_ask=D("9000"), observed_at=NOW - timedelta(seconds=age))
    assert _run(BUY, quote).action == "fire"


def test_the_plans_own_maximum_age_decides_not_a_module_default() -> None:
    params = {**BUY.trigger_params, "max_quote_age_seconds": "2"}
    quote = _quote(best_ask=D("9000"), observed_at=NOW - timedelta(seconds=3))
    decision = rules.evaluate(
        trigger_kind=BUY.trigger_kind,
        trigger_params=params,
        price_lower=BUY.price_lower,
        price_upper=BUY.price_upper,
        quote=quote,
        now=NOW,
    )
    assert decision.reason == "quote_stale"
    del params["max_quote_age_seconds"]
    decision = rules.evaluate(
        trigger_kind=BUY.trigger_kind,
        trigger_params=params,
        price_lower=BUY.price_lower,
        price_upper=BUY.price_upper,
        quote=quote,
        now=NOW,
    )
    assert decision.reason == "max_quote_age_unknown"


def test_an_unknown_trigger_kind_is_refused() -> None:
    decision = rules.evaluate(
        trigger_kind="price_at_or_below",
        trigger_params=BUY.trigger_params,
        price_lower=BUY.price_lower,
        price_upper=BUY.price_upper,
        quote=_quote(),
        now=NOW,
    )
    assert decision.reason == "trigger_kind_unsupported"


def test_the_nxt_buy_plan_refuses_a_krx_quote() -> None:
    nxt = rules.buy_rule(
        session="nxt_pre",
        venue="NXT",
        buy_limit=D("10000"),
        buy_max=D("10200"),
        quantity=D("1"),
    )
    quote = _quote(session="krx_regular", venue="KRX", best_ask=D("9000"))
    assert _run(nxt, quote).reason == "quote_other_session"
    assert _run(nxt, replace(quote, session="nxt_pre")).reason == "quote_other_venue"
    assert _run(nxt, replace(quote, session="nxt_pre", venue="NXT")).action == "fire"


# --- long horizon: hold is a valid output; the short target is apart ---------


@pytest.mark.parametrize(
    ("thesis", "judgement", "days"),
    [
        ("intact", "hold", 14),
        ("unreviewed", "hold", 7),
        ("weakened", "reduce", 7),
        ("broken", "exit", 1),
    ],
)
def test_the_long_horizon_judgement_follows_the_thesis_state(
    thesis, judgement, days
) -> None:
    verdict = rules.judge_long_horizon(thesis_state=thesis, as_of=date(2026, 12, 2))
    assert verdict.judgement == judgement
    assert verdict.thesis_state == thesis
    assert verdict.next_review_date == date(2026, 12, 2) + timedelta(days=days)


def test_min_bid_depth_means_the_size_at_the_best_bid() -> None:
    # 99 resting at the best bid, however much sits below it, does not cover 100
    quote = _quote(best_bid=D("10900"), bid_depth=D("99"))
    assert _run(REDUCE, quote).reason == "bid_depth_below_quantity"


def test_the_short_term_target_is_not_an_input_to_the_long_judgement() -> None:
    import inspect

    assert set(inspect.signature(rules.judge_long_horizon).parameters) == {
        "thesis_state",
        "as_of",
    }
    # Reaching the target fires the short reduce row's target leg, and only that.
    decision = _run(REDUCE, _quote(best_bid=D("10900"), bid_depth=D("100")))
    assert decision.leg == "target"
    assert (
        rules.judge_long_horizon(
            thesis_state="intact", as_of=date(2026, 12, 2)
        ).judgement
        == "hold"
    )


def test_an_unknown_thesis_state_is_refused() -> None:
    with pytest.raises(rules.RuleRefused):
        rules.judge_long_horizon(thesis_state="maybe", as_of=date(2026, 12, 2))
