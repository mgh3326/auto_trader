"""Live KIS child decisions preserve the gateway's locked order boundary."""

from dataclasses import replace

from app.schemas.execution_intent import SubmitChild
from app.services.execution_intent_gateway.decisions import Refusal, decide
from app.services.kis_mock_runner.control import KillMode
from tests.services.execution_intent_gateway.support import NOW, intent_snapshot


def live_intent(**changes):
    return intent_snapshot(
        account="kis_live",
        schema_version=3,
        level_plan_id=1,
        strategy="level_plan.v1",
        **changes,
    )


def decide_submit(intent, quantity, price, *, enabled=True):
    child = SubmitChild(
        action="submit",
        intent_id=intent.intent_id,
        idempotency_key="live-child-1",
        quantity=quantity,
        limit_price_krw=price,
    )
    return decide(
        child,
        intent=intent,
        children=[],
        now=NOW,
        kill_mode=KillMode.ACTIVE,
        forwarder_accounts=frozenset({"kis_live"}),
        allow_live_kis=enabled,
    )


def test_live_account_is_closed_without_explicit_gateway_authority():
    intent = live_intent()
    assert (
        decide_submit(intent, 1, 70_000, enabled=False).refusal
        == Refusal.ACCOUNT_NOT_MOCK
    )


def test_only_level_plan_v3_is_eligible_for_live_kis():
    intent = live_intent()
    assert (
        decide_submit(replace(intent, schema_version=1), 1, 70_000).refusal
        == Refusal.ACCOUNT_NOT_MOCK
    )
    assert (
        decide_submit(replace(intent, level_plan_id=None), 1, 70_000).refusal
        == Refusal.ACCOUNT_NOT_MOCK
    )


def test_live_child_cannot_exceed_the_stage_one_order_cap():
    intent = live_intent(
        max_quantity=20,
        max_notional_krw=2_000_000,
        limit_price_krw=100_000,
        max_position_after=20,
    )
    assert decide_submit(intent, 10, 100_000).refusal is None
    assert decide_submit(intent, 11, 100_000).refusal == Refusal.STAGE_ONE_CAP_EXCEEDED
