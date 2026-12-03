"""Live KIS child decisions preserve the gateway's locked order boundary."""

from contextlib import asynccontextmanager
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from app.schemas.execution_intent import SubmitChild
from app.services.execution_intent_gateway.decisions import ChildState, Refusal, decide
from app.services.execution_intent_gateway.forward_result import ForwardResult
from app.services.execution_intent_gateway.gateway import IntentGateway
from app.services.execution_intent_gateway.live_authority import KIS_LIVE_ENABLED_ENV
from app.services.kis_mock_runner.control import KillMode
from tests.services.execution_intent_gateway.support import (
    ENABLED,
    NOW,
    FakeBroker,
    FakeKillSwitch,
    MemoryGatewayStore,
    intent_snapshot,
)


@pytest.fixture(autouse=True)
def no_live_ledger_database(monkeypatch):
    from app.mcp_server.tooling import kis_live_ledger

    monkeypatch.setattr(
        kis_live_ledger, "_record_kis_live_cancel_ack", AsyncMock(return_value=0)
    )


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


class PassingPlanGuard:
    @asynccontextmanager
    async def pre_send(self, intent, action):
        yield None


class LiveFakeBroker(FakeBroker):
    async def submit(self, intent, request):
        from app.services.brokers.kis.domestic_attempt import current_attempt

        attempt = current_attempt()
        assert attempt is not None
        attempt.expects_order_ack = True
        attempt.dispatched()
        result = await super().submit(intent, request)
        if result.accepted:
            attempt.observe(
                200, {"rt_cd": "0", "output": {"ODNO": result.broker_order_id}}
            )
        return result


def gateway_harness(*, flag="true", kill_mode=KillMode.ACTIVE):
    intent = live_intent()
    events = []
    store = MemoryGatewayStore(intent, events=events)
    broker = LiveFakeBroker(events=events)
    live_kill = FakeKillSwitch(kill_mode)
    gateway = IntentGateway(
        store=store,
        forwarders={"kis_live": broker},
        kill_switch=FakeKillSwitch(),
        live_kill_switch=live_kill,
        environment={**ENABLED, KIS_LIVE_ENABLED_ENV: flag},
        plan_guard=PassingPlanGuard(),
        clock=lambda: NOW,
    )
    child = SubmitChild(
        action="submit",
        intent_id=intent.intent_id,
        idempotency_key="live-child-1",
        quantity=1,
        limit_price_krw=70_000,
    )
    return gateway, store, broker, live_kill, child, events


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", ["false", "TRUE", "1", ""])
async def test_live_switch_refuses_before_reservation_or_forward(flag):
    gateway, store, broker, kill, child, _ = gateway_harness(flag=flag)
    outcome = await gateway.handle(child, confirm=True)
    assert outcome.reason == "kis_live_disabled"
    assert store.children == [] and broker.calls == [] and kill.reads == 0


@pytest.mark.asyncio
async def test_live_kill_refuses_before_forward():
    gateway, store, broker, _, child, _ = gateway_harness(
        kill_mode=KillMode.GLOBAL_FREEZE
    )
    outcome = await gateway.handle(child, confirm=True)
    assert outcome.reason == "submissions_killed"
    assert store.child(child.idempotency_key).state is ChildState.REFUSED
    assert broker.calls == []


@pytest.mark.asyncio
async def test_uncertain_live_child_is_journaled_before_send_and_never_resent():
    gateway, store, broker, _, child, events = gateway_harness()
    broker.raises = TimeoutError()
    first = await gateway.handle(child, confirm=True)
    second = await gateway.handle(child, confirm=True)
    assert first.status == second.status == "uncertain"
    assert second.replayed is True
    assert len(broker.calls) == 1
    assert events.index("journal:sending:live-child-1") < events.index(
        "forward:submit:live-child-1"
    )
    assert store.child(child.idempotency_key).state is ChildState.UNCERTAIN


@pytest.mark.asyncio
async def test_live_disable_still_replays_or_conflicts_an_existing_key():
    gateway, store, broker, _, child, _ = gateway_harness()
    broker.raises = TimeoutError()
    first = await gateway.handle(child, confirm=True)
    gateway._environment[KIS_LIVE_ENABLED_ENV] = "false"
    replay = await gateway.handle(child, confirm=True)
    conflict = await gateway.handle(
        child.model_copy(update={"quantity": 2}), confirm=True
    )
    fresh = await gateway.handle(
        child.model_copy(update={"idempotency_key": "new-key"}), confirm=True
    )
    assert first.status == replay.status == "uncertain" and replay.replayed
    assert conflict.status == "conflict"
    assert fresh.reason == "kis_live_disabled"
    assert len(store.children) == len(broker.calls) == 1


@pytest.mark.asyncio
async def test_proven_unsent_live_child_replays_as_a_refusal():
    gateway, store, broker, _, child, _ = gateway_harness()

    async def refused(intent, request):
        return ForwardResult(False, None, {}, not_sent_reason="strategy_not_live")

    broker.submit = refused
    first = await gateway.handle(child, confirm=True)
    second = await gateway.handle(child, confirm=True)
    assert first.status == second.status == "refused"
    assert first.reason == second.reason == "strategy_not_live"
    assert second.replayed is True
    assert store.child(child.idempotency_key).state is ChildState.NOT_SENT


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "length,expected", [(40, "accepted"), (41, "refused"), (128, "refused")]
)
async def test_live_submit_key_must_fit_the_existing_order_ledger(length, expected):
    gateway, _, broker, _, child, _ = gateway_harness()
    child = child.model_copy(update={"idempotency_key": "x" * length})
    result = await gateway.handle(child, confirm=True)
    assert result.status == expected
    if length > 40:
        assert result.reason == "child_shape_invalid_for_account"
        assert broker.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first_reason,expected", [("broker_rejected", "accepted"), (None, "refused")]
)
async def test_live_new_submit_uses_capacity_only_after_proven_no_order(
    first_reason, expected
):
    gateway, _, broker, _, child, _ = gateway_harness()
    child = child.model_copy(update={"quantity": 10})
    calls = []

    async def submit(intent, request):
        from app.services.brokers.kis.domestic_attempt import current_attempt

        attempt = current_attempt()
        assert attempt is not None
        attempt.expects_order_ack = True
        attempt.dispatched()
        calls.append(request.idempotency_key)
        if len(calls) == 1:
            return ForwardResult(False, None, {}, not_sent_reason=first_reason)
        attempt.observe(200, {"rt_cd": "0", "output": {"ODNO": "123"}})
        return ForwardResult(True, "123", {"success": True})

    broker.submit = submit
    first = await gateway.handle(child, confirm=True)
    second = await gateway.handle(
        child.model_copy(update={"idempotency_key": "second-key"}), confirm=True
    )
    assert first.status == ("refused" if first_reason else "uncertain")
    assert second.status == expected
    assert len(calls) == (2 if first_reason else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prior_state,expected",
    [
        (ChildState.NOT_SENT, "accepted"),
        (ChildState.UNCERTAIN, "refused"),
    ],
)
async def test_only_proven_unsent_cancel_allows_a_new_cancel_key(prior_state, expected):
    from app.schemas.execution_intent import CancelChild
    from app.services.execution_intent_gateway.decisions import ChildSnapshot

    gateway, store, _, _, submit, _ = gateway_harness()
    assert (await gateway.handle(submit, confirm=True)).status == "accepted"
    prior = ChildSnapshot(
        child_id=2,
        idempotency_key="old-cancel",
        request_digest="digest",
        action="cancel",
        target_idempotency_key=submit.idempotency_key,
        quantity=None,
        limit_price_krw=None,
        state=prior_state,
        refusal_reason="lower_guard_refused"
        if prior_state == ChildState.NOT_SENT
        else None,
        broker_order_id=None,
        result=None,
        created_at=NOW,
    )
    store.children.append(prior)
    store._intent_of_child[prior.child_id] = submit.intent_id
    cancel = CancelChild(
        action="cancel",
        intent_id=submit.intent_id,
        idempotency_key="new-cancel",
        target_idempotency_key=submit.idempotency_key,
    )
    result = await gateway.handle(cancel, confirm=True)
    assert result.status == expected
    if prior_state == ChildState.UNCERTAIN:
        assert result.reason == "target_superseded"
