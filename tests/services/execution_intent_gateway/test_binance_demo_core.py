"""hk 8793 — the Binance Spot Demo account: schema, closed rules, migration.

Acceptance item 1 (account for v3 level-plan intents; USDT units) and the
constraints that the journal and the model agree.
"""

from __future__ import annotations

import importlib.util
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.models import execution_intent as model
from app.schemas.execution_intent import (
    BINANCE_USDT_SCALE,
    MAX_BINANCE_DEMO_NOTIONAL_E8,
    BinanceDemoSubmitChild,
    e8_to_usdt,
    parse_child_request,
    usdt_to_e8,
)
from app.services.execution_intent_gateway import binance_demo_decisions as rules
from app.services.execution_intent_gateway.decisions import ChildState, Refusal
from tests.services.execution_intent_gateway.binance_demo_support import (
    NOW,
    binance_intent,
    child,
    reduce_intent,
    submit_request,
)

ROOT = Path(__file__).resolve().parents[3]
MIGRATION = ROOT / "alembic/versions/20261212_hk8793_binance_demo_intent.py"


def _migration():
    spec = importlib.util.spec_from_file_location("hk8793", MIGRATION)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


FACTS = rules.BinanceFacts(
    latest_plan_version=4,
    prior_unsettled=False,
    executor_owns_plan=False,
    buys_enabled=True,
    remaining_proven=Decimal("1"),
)


def test_usdt_units_round_trip_exactly() -> None:
    assert BINANCE_USDT_SCALE == 10**8
    assert usdt_to_e8("0.662817") == 66_281_700
    assert usdt_to_e8("41831.2") == 4_183_120_000_000
    assert e8_to_usdt(66_281_700) == "0.662817"
    assert e8_to_usdt(usdt_to_e8("41831.20000001")) == "41831.20000001"


def test_the_notional_cap_is_hk_8701s_per_order_cap() -> None:
    from app.services.brokers.binance.spot_demo.mcp_orders import (
        MAX_ORDER_NOTIONAL_USDT,
    )

    assert MAX_BINANCE_DEMO_NOTIONAL_E8 == int(MAX_ORDER_NOTIONAL_USDT) * 10**8


def test_the_child_wire_is_decimal_strings_and_routes_by_price_field() -> None:
    payload = {
        "action": "submit",
        "intent_id": str(uuid4()),
        "idempotency_key": "lps:" + "e" * 32,
        "quantity_decimal": "0.00212",
        "limit_price_usdt": "50000.01",
    }
    parsed = parse_child_request(payload)
    assert isinstance(parsed, BinanceDemoSubmitChild)
    assert parsed.limit_price_e8 == 5_000_001_000_000
    for bad in (
        {**payload, "limit_price_usdt": 50000.01},  # a float is not a decimal string
        {**payload, "quantity_decimal": "0"},
        {**payload, "quantity_decimal": "1e-3"},
        {**payload, "limit_price_usdt": "0.000000001"},  # nine places
        {**payload, "extra": 1},
    ):
        with pytest.raises(ValidationError):
            parse_child_request(bad)


def test_a_buy_inside_the_bounds_can_reserve() -> None:
    intent = binance_intent()
    decision = rules.decide_binance_child(
        submit_request(intent.intent_id),
        intent=intent,
        children=[],
        facts=FACTS,
        now=NOW,
    )
    assert decision.refusal is None and decision.journal


def test_buy_cutover_defaults_closed_at_reservation_and_send() -> None:
    intent = binance_intent()
    facts = rules.BinanceFacts(4, False, False)
    decision = rules.decide_binance_child(
        submit_request(intent.intent_id),
        intent=intent,
        children=[],
        facts=facts,
        now=NOW,
    )
    assert decision.refusal is Refusal.BINANCE_DEMO_BUYS_DISABLED
    assert not decision.journal
    assert (
        rules.check_before_send(intent, facts=facts, now=NOW)
        == "binance_demo_buys_disabled"
    )


@pytest.mark.parametrize(
    ("facts", "expected"),
    [
        (rules.BinanceFacts(5, False, False), Refusal.PLAN_VERSION_STALE),
        (rules.BinanceFacts(None, False, False), Refusal.PLAN_VERSION_STALE),
        (rules.BinanceFacts(4, True, False), Refusal.PRIOR_INTENT_UNSETTLED),
        (rules.BinanceFacts(4, False, True), Refusal.STRATEGY_NOT_LIVE),
    ],
)
def test_the_facts_refuse_and_the_row_is_kept(facts, expected) -> None:
    intent = reduce_intent(
        limit_price_krw=50_000 * 10**8,
    )
    decision = rules.decide_binance_child(
        submit_request(intent.intent_id),
        intent=intent,
        children=[],
        facts=facts,
        now=NOW,
    )
    assert decision.refusal is expected and decision.journal


def test_expiry_price_bound_and_caps() -> None:
    intent = reduce_intent(
        limit_price_krw=50_000 * 10**8,
    )
    request = submit_request(intent.intent_id)
    late = rules.decide_binance_child(
        request,
        intent=intent,
        children=[],
        facts=FACTS,
        now=intent.expires_at + timedelta(seconds=1),
    )
    assert late.refusal is Refusal.AUTHORIZATION_EXPIRED
    dear = request.model_copy(update={"limit_price_usdt": "49999.99"})
    assert (
        rules.decide_binance_child(
            dear, intent=intent, children=[], facts=FACTS, now=NOW
        ).refusal
        is Refusal.PRICE_OUTSIDE_BOUND
    )
    # Everything an intent ever sent counts, an uncertain row included.
    sent = [child(state=ChildState.UNCERTAIN, quantity="0.002")]
    assert (
        rules.decide_binance_child(
            request, intent=intent, children=sent, facts=FACTS, now=NOW
        ).refusal
        is Refusal.QUANTITY_CAP_EXCEEDED
    )
    big = reduce_intent(
        limit_price_krw=50_000 * 10**8,
        max_quantity_decimal=Decimal("1"),
        max_position_after_decimal=Decimal("1"),
        max_notional_krw=10_000 * 10**8,
    )
    huge = submit_request(big.intent_id).model_copy(update={"quantity_decimal": "0.5"})
    assert (
        rules.decide_binance_child(
            huge, intent=big, children=[], facts=FACTS, now=NOW
        ).refusal
        is Refusal.LOCKED_ENVELOPE_CAP_EXCEEDED
    )


def test_a_reduce_never_sells_below_its_floor() -> None:
    intent = reduce_intent()
    request = submit_request(intent.intent_id).model_copy(
        update={"limit_price_usdt": "51999.99"}
    )
    assert (
        rules.decide_binance_child(
            request, intent=intent, children=[], facts=FACTS, now=NOW
        ).refusal
        is Refusal.PRICE_OUTSIDE_BOUND
    )


def test_not_sent_reasons_are_the_migrations_closed_list() -> None:
    migration = _migration()
    assert set(migration.BINANCE_NOT_SENT_REASONS) == set(rules.NOT_SENT_REASONS)
    assert rules.not_sent_reason("nonsense") == "lower_guard_refused"


def test_migration_checks_equal_the_model() -> None:
    migration = _migration()
    assert migration.INTENT_V3_WITH_BINANCE_SQL == model.INTENT_V3_WITH_BINANCE_SQL
    assert (
        migration.BINANCE_DEMO_LEVEL_PLAN_BRANCH_SQL
        == model.BINANCE_DEMO_LEVEL_PLAN_BRANCH_SQL
    )
    assert "binance_spot_demo" in migration.INTENT_ACCOUNT_BY_VERSION_SQL
    # Downgrade refuses while a Binance demo row exists (the journal is immutable).
    assert "binance_spot_demo" in migration.DOWNGRADE_GUARD


# ------------------------------------------------ review findings (mergewake)
def test_both_reduce_legs_draw_on_one_pool_of_proven_fills() -> None:
    """A target and a stop must not spend the same fill: the facts carry what the
    account's proven fills still cover, net of every settled and pending sell."""
    intent = reduce_intent(max_quantity_decimal=Decimal("0.002"))
    request = submit_request(intent.intent_id).model_copy(
        update={"limit_price_usdt": "52000"}
    )
    for remaining, refused in (
        (Decimal("0.002"), False),
        (Decimal("0.0019"), True),  # a pending sibling leg already holds part of it
        (Decimal("0"), True),
        (None, True),  # unread: unproven
    ):
        facts = rules.BinanceFacts(4, False, False, remaining_proven=remaining)
        decision = rules.decide_binance_child(
            request, intent=intent, children=[], facts=facts, now=NOW
        )
        assert (decision.refusal is Refusal.QUANTITY_CAP_EXCEEDED) is refused


def test_a_buy_without_proven_position_obeys_its_price_cap() -> None:
    intent = binance_intent()
    facts = rules.BinanceFacts(
        4, False, False, buys_enabled=True, remaining_proven=Decimal("0")
    )
    decision = rules.decide_binance_child(
        submit_request(intent.intent_id),
        intent=intent,
        children=[],
        facts=facts,
        now=NOW,
    )
    assert decision.refusal is None
    request = submit_request(intent.intent_id).model_copy(
        update={"limit_price_usdt": "50000.01"}
    )
    assert (
        rules.decide_binance_child(
            request, intent=intent, children=[], facts=facts, now=NOW
        ).refusal
        is Refusal.PRICE_OUTSIDE_BOUND
    )
    assert (
        rules.check_before_send(
            intent, facts=facts, now=NOW, limit_price_e8=request.limit_price_e8
        )
        == "price_outside_bound"
    )


def test_a_paused_strategy_or_a_dropped_batch_refuses_reservation_and_send() -> None:
    intent = reduce_intent(
        limit_price_krw=50_000 * 10**8,
    )
    request = submit_request(intent.intent_id)
    paused = rules.BinanceFacts(4, False, False, strategy_authorized=False)
    dropped = rules.BinanceFacts(4, False, False, in_current_batch=False)
    assert (
        rules.decide_binance_child(
            request, intent=intent, children=[], facts=paused, now=NOW
        ).refusal
        is Refusal.STRATEGY_NOT_LIVE
    )
    assert (
        rules.decide_binance_child(
            request, intent=intent, children=[], facts=dropped, now=NOW
        ).refusal
        is Refusal.PLAN_VERSION_STALE
    )
    assert rules.check_before_send(intent, facts=paused, now=NOW) == "strategy_not_live"
    assert (
        rules.check_before_send(intent, facts=dropped, now=NOW) == "plan_version_stale"
    )


def test_the_send_check_counts_the_childs_own_quantity_against_the_pool() -> None:
    intent = reduce_intent()
    pool = rules.BinanceFacts(4, False, False, remaining_proven=Decimal("0.001"))
    assert (
        rules.check_before_send(intent, facts=pool, now=NOW, quantity=Decimal("0.002"))
        == "quantity_cap_exceeded"
    )
    assert (
        rules.check_before_send(intent, facts=pool, now=NOW, quantity=Decimal("0.001"))
        is None
    )


def test_entry_plan_exit_ceiling_limits_reservation_and_final_send() -> None:
    from dataclasses import replace

    intent = reduce_intent()
    facts = replace(FACTS, exit_price_ceiling=Decimal("52000"))
    for price, expected in (("52000", None), ("52001", Refusal.PRICE_OUTSIDE_BOUND)):
        request = submit_request(intent.intent_id).model_copy(
            update={"quantity_decimal": "0.001", "limit_price_usdt": price}
        )
        assert (
            rules.decide_binance_child(
                request, intent=intent, children=[], facts=facts, now=NOW
            ).refusal
            is expected
        )
        assert rules.check_before_send(
            intent,
            facts=facts,
            now=NOW,
            quantity=Decimal("0.001"),
            limit_price_e8=request.limit_price_e8,
        ) == (expected.value if expected is not None else None)
