"""hk 8463: the gateway forwards a toss_live level plan intent like kis_live."""

from contextlib import asynccontextmanager
from dataclasses import replace

import pytest

from app.schemas.execution_intent import AmendChild, SubmitChild
from app.services.execution_intent_gateway.decisions import ChildState, Refusal, decide
from app.services.execution_intent_gateway.forward_result import ForwardResult
from app.services.execution_intent_gateway.gateway import IntentGateway
from app.services.execution_intent_gateway.live_authority import (
    KIS_LIVE_ENABLED_ENV,
    TOSS_LIVE_US_ENABLED_ENV,
)
from app.services.kis_mock_runner.control import KillMode
from tests.services.execution_intent_gateway.support import (
    ENABLED,
    NOW,
    FakeBroker,
    FakeKillSwitch,
    MemoryGatewayStore,
    intent_snapshot,
)


def toss_intent(**changes):
    values = {
        "account": "toss_live",
        "venue": "us",
        "symbol": "AAPL",
        "schema_version": 3,
        "level_plan_id": 1,
        "plan_venue": "US",
        "strategy": "level_plan.v1",
        # whole USD cents: 1 share at 200.00 USD
        "max_quantity": 5,
        "max_notional_krw": 100_000,
        "limit_price_krw": 20_000,
        "max_position_after": 5,
    }
    return intent_snapshot(**{**values, **changes})


def submit(intent, quantity=1, price=20_000, key="toss-child-1"):
    return SubmitChild(
        action="submit",
        intent_id=intent.intent_id,
        idempotency_key=key,
        quantity=quantity,
        limit_price_krw=price,
    )


def decide_submit(intent, request, *, toss=True):
    return decide(
        request,
        intent=intent,
        children=[],
        now=NOW,
        kill_mode=KillMode.ACTIVE,
        forwarder_accounts=frozenset({"toss_live"}),
        allow_live_toss=toss,
    )


def test_toss_live_is_closed_without_explicit_gateway_authority():
    intent = toss_intent()
    assert decide_submit(intent, submit(intent), toss=False).refusal == (
        Refusal.ACCOUNT_NOT_MOCK
    )
    assert decide_submit(intent, submit(intent)).refusal is None


def test_toss_live_kis_authority_does_not_open_toss():
    intent = toss_intent()
    decision = decide(
        submit(intent),
        intent=intent,
        children=[],
        now=NOW,
        kill_mode=KillMode.ACTIVE,
        forwarder_accounts=frozenset({"toss_live"}),
        allow_live_kis=True,
    )
    assert decision.refusal == Refusal.ACCOUNT_NOT_MOCK


def test_only_level_plan_v3_is_eligible_for_toss_live():
    intent = toss_intent()
    for changed in (
        replace(intent, schema_version=1),
        replace(intent, level_plan_id=None),
    ):
        assert decide_submit(changed, submit(changed)).refusal == (
            Refusal.ACCOUNT_NOT_MOCK
        )


def test_toss_live_stage_one_is_1500_usd_in_cents():
    intent = toss_intent(
        max_quantity=20, max_notional_krw=400_000, max_position_after=20
    )
    assert decide_submit(intent, submit(intent, 7, 20_000)).refusal is None
    assert decide_submit(intent, submit(intent, 8, 20_000)).refusal == (
        Refusal.STAGE_ONE_CAP_EXCEEDED
    )


def test_toss_live_amend_is_refused():
    intent = toss_intent()
    amend = AmendChild(
        action="amend",
        intent_id=intent.intent_id,
        idempotency_key="toss-amend-1",
        target_idempotency_key="toss-child-1",
        quantity=1,
        limit_price_krw=20_000,
    )
    assert decide_submit(intent, amend).refusal == (
        Refusal.AMEND_UNSUPPORTED_FOR_ACCOUNT
    )


class PassingPlanGuard:
    def __init__(self):
        self.entered = 0

    @asynccontextmanager
    async def pre_send(self, intent, action):
        self.entered += 1
        yield None


def harness(*, flag="true", kill_mode=KillMode.ACTIVE, toss_kill=True):
    intent = toss_intent()
    events: list[str] = []
    store = MemoryGatewayStore(intent, events=events)
    broker = FakeBroker(events=events)
    kill = FakeKillSwitch(kill_mode)
    guard = PassingPlanGuard()
    gateway = IntentGateway(
        store=store,
        forwarders={"toss_live": broker},
        kill_switch=FakeKillSwitch(),
        toss_live_kill_switch=kill if toss_kill else None,
        environment={**ENABLED, TOSS_LIVE_US_ENABLED_ENV: flag},
        plan_guard=guard,
        clock=lambda: NOW,
    )
    return gateway, store, broker, kill, guard, submit(intent)


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", ["false", "TRUE", "1", ""])
async def test_toss_switch_refuses_before_reservation_or_forward(flag):
    gateway, store, broker, kill, _, child = harness(flag=flag)
    outcome = await gateway.handle(child, confirm=True)
    assert outcome.reason == "toss_live_us_disabled"
    assert store.children == [] and broker.calls == [] and kill.reads == 0


@pytest.mark.asyncio
async def test_kis_switch_does_not_open_toss():
    gateway, store, broker, _, _, child = harness(flag="false")
    gateway._environment[KIS_LIVE_ENABLED_ENV] = "true"
    outcome = await gateway.handle(child, confirm=True)
    assert outcome.reason == "toss_live_us_disabled"
    assert store.children == [] and broker.calls == []


@pytest.mark.asyncio
async def test_toss_without_its_kill_row_is_killed():
    gateway, store, broker, _, _, child = harness(toss_kill=False)
    outcome = await gateway.handle(child, confirm=True)
    assert outcome.reason == "submissions_killed"
    assert store.children == [] and broker.calls == []


@pytest.mark.asyncio
async def test_toss_kill_row_refuses_before_forward():
    gateway, store, broker, kill, _, child = harness(kill_mode=KillMode.GLOBAL_FREEZE)
    outcome = await gateway.handle(child, confirm=True)
    assert outcome.reason == "submissions_killed"
    assert kill.reads == 1
    assert store.child(child.idempotency_key).state is ChildState.REFUSED
    assert broker.calls == []


@pytest.mark.asyncio
async def test_toss_submit_is_journaled_before_send_under_the_plan_guard():
    gateway, store, broker, _, guard, child = harness()
    outcome = await gateway.handle(child, confirm=True)
    assert outcome.status == "accepted"
    assert guard.entered == 1
    assert store.events.index("journal:sending:toss-child-1") < store.events.index(
        "forward:submit:toss-child-1"
    )
    replay = await gateway.handle(child, confirm=True)
    assert replay.replayed is True and len(broker.calls) == 1


@pytest.mark.asyncio
async def test_toss_uncertain_send_is_never_resent():
    gateway, store, broker, _, _, child = harness()
    broker.raises = TimeoutError()
    first = await gateway.handle(child, confirm=True)
    second = await gateway.handle(child, confirm=True)
    assert first.status == second.status == "uncertain"
    assert len(broker.calls) == 1
    assert store.child(child.idempotency_key).state is ChildState.UNCERTAIN


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("reason", "state"),
    [
        ("session_closed", ChildState.NOT_SENT),
        ("toss_live_us_disabled", ChildState.NOT_SENT),
        ("broker_rejected", ChildState.NOT_SENT),
        # The other account's gate never proves a Toss child unsent.
        ("kis_live_disabled", ChildState.UNCERTAIN),
        # hk 8288's NXT pilot reasons prove nothing about a Toss child.
        ("pilot_killed", ChildState.UNCERTAIN),
        ("kis_live_nxt_disabled", ChildState.UNCERTAIN),
        ("not_a_live_reason", ChildState.UNCERTAIN),
    ],
)
async def test_toss_proven_unsent_uses_only_its_own_reasons(reason, state):
    gateway, store, broker, _, _, child = harness()

    async def refused(intent, request):
        return ForwardResult(False, None, {}, not_sent_reason=reason)

    broker.submit = refused
    await gateway.handle(child, confirm=True)
    assert store.child(child.idempotency_key).state is state


@pytest.mark.asyncio
async def test_toss_order_id_without_acceptance_stays_uncertain():
    gateway, store, broker, _, _, child = harness()

    async def ledger_missing(intent, request):
        return ForwardResult(False, "T-1", {"ledger_missing": True})

    broker.submit = ledger_missing
    outcome = await gateway.handle(child, confirm=True)
    assert outcome.status == "uncertain"
    row = store.child(child.idempotency_key)
    assert row.state is ChildState.UNCERTAIN and row.broker_order_id == "T-1"
