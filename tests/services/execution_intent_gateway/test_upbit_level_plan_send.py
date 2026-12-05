"""Upbit plan send authority and replay, with a fake transport and fake locks."""

from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.mcp_server.tooling import order_execution
from app.mcp_server.tooling.crypto_prevalidated_wire import PrevalidatedCryptoWire
from app.schemas.execution_intent import UpbitLevelPlanIntentV3, UpbitSubmitChild
from app.services.brokers.kis.pre_send import PreSendFreshnessError
from app.services.execution_intent_gateway import (
    level_plan_source,
    live_authority,
    plan_binding,
    upbit_store,
)
from app.services.execution_intent_gateway.decisions import (
    ChildSnapshot,
    ChildState,
    Refusal,
)
from app.services.execution_intent_gateway.gateway import IntentGateway
from app.services.execution_intent_gateway.plan_binding import (
    snapshot_of_upbit_level_plan,
)
from app.services.execution_intent_gateway.upbit_decisions import (
    AccountReads,
    decide_upbit_child,
)
from app.services.execution_intent_gateway.upbit_gateway import UpbitGatewayPath
from app.services.execution_intent_gateway.upbit_live_forwarder import (
    UpbitLiveForwarder,
)
from app.services.kis_mock_runner.control import KillMode
from tests.services.execution_intent_gateway.support import (
    FakeKillSwitch,
    MemoryGatewayStore,
)
from tests.services.execution_intent_gateway.test_upbit_level_plan import (
    upbit_plan_intent,
)
from tests.services.execution_intent_gateway.upbit_support import (
    FakeShadowForwarder,
    MemoryUpbitStore,
    facts,
)

NOW = datetime(2026, 12, 5, 1, tzinfo=UTC)
ENV = {
    "EXECUTION_INTENT_GATEWAY_ENABLED": "true",
    "EXECUTION_INTENT_GATEWAY_UPBIT_LIVE_ENABLED": "true",
}


class PlanGuard:
    def __init__(self, refusal=None):
        self.refusal = refusal
        self.held = False

    @asynccontextmanager
    async def pre_send(self, intent, action):
        self.held = True
        try:
            yield self.refusal
        finally:
            self.held = False


class Session:
    def __init__(self):
        self.open = False

    async def __aenter__(self):
        self.open = True
        return self

    async def __aexit__(self, *args):
        self.open = False

    async def execute(self, statement, params=None):
        return None

    async def rollback(self):
        self.open = False

    async def invalidate(self):
        self.open = False


class Kill(FakeKillSwitch):
    async def read_for_send(self, session, *, account):
        assert session.open and account == "upbit_live"
        return SimpleNamespace(mode=self.mode)


class Wire:
    def __init__(self, session, guard, *, raises=False):
        self.session = session
        self.guard = guard
        self.sends = 0
        self.raises = raises

    async def __call__(self, **kwargs):
        try:
            await kwargs["pre_send_hook"]()
        except PreSendFreshnessError as exc:
            return {
                "success": False,
                "pre_send_blocked": True,
                "reason_codes": list(exc.reason_codes),
            }
        assert self.session.open and self.guard.held
        assert kwargs["prevalidated_wire"] == PrevalidatedCryptoWire(
            price_krw=100_000_000, volume=Decimal("0.01000000")
        )
        self.sends += 1
        if self.raises:
            raise TimeoutError("outcome unknown")
        return {"success": True, "broker_status": "accepted", "order_id": "uuid-1"}


def setup_send(
    monkeypatch,
    *,
    stage="live",
    kill=KillMode.ACTIVE,
    ref=None,
    env=None,
    latest=4,
    raises=False,
):
    intent = snapshot_of_upbit_level_plan(
        UpbitLevelPlanIntentV3.model_validate(upbit_plan_intent())
    )
    if ref is None:
        ref = intent.plan_account_ref
    session = Session()
    guard = PlanGuard()
    wire = Wire(session, guard, raises=raises)

    class Reader:
        def __init__(self, session_arg, *, prove_send_lock=False):
            assert session_arg is session and prove_send_lock

        async def current(self, strategy):
            if stage == "unavailable":
                raise OSError("registry unavailable")
            return live_authority.StrategyStage(strategy, stage, ["upbit"])

        async def send_lock_still_owned(self, strategy, *, plan_symbol, plan_market):
            assert (
                session.open and plan_symbol == intent.symbol and plan_market == "upbit"
            )
            return True

    async def arm(*args, **kwargs):
        return True

    async def latest_plan(*args, **kwargs):
        return latest

    monkeypatch.setattr(live_authority, "SqlStrategyReader", Reader)
    monkeypatch.setattr(live_authority, "arm_transaction_timeouts", arm)
    monkeypatch.setattr(level_plan_source, "latest_level_plan_version", latest_plan)
    monkeypatch.setattr(order_execution, "_place_order_impl", wire)
    store = MemoryUpbitStore(intent, facts=facts(now=NOW))
    control = Kill(kill)
    forwarder = UpbitLiveForwarder(
        facts=store,
        kill_switch=control,
        environment=ENV if env is None else env,
        clock=lambda: NOW,
        account_ref=lambda: ref,
        session_factory=lambda: session,
        plan_guard=guard,
    )
    request = UpbitSubmitChild(
        action="submit",
        intent_id=intent.intent_id,
        idempotency_key="lps:send-test",
        quantity_decimal="0.01000000",
        limit_price_krw=100_000_000,
    )
    return intent, request, forwarder, store, control, wire, guard, session


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"stage": "paused"}, "strategy_not_live"),
        ({"stage": "unavailable"}, "strategy_unavailable"),
        ({"kill": KillMode.GLOBAL_FREEZE}, "submissions_killed"),
        ({"ref": "upbit:upbit:" + "b" * 64}, "account_mismatch"),
        ({"env": {}}, "upbit_live_disabled"),
        ({"latest": 5}, "plan_version_stale"),
    ],
)
async def test_send_refuses_each_missing_authority_without_a_post(
    monkeypatch, changes, reason
):
    intent, request, forwarder, _, _, wire, guard, session = setup_send(
        monkeypatch, **changes
    )
    result = await forwarder.submit(intent, request, child_id=1)
    assert result.not_sent_reason == reason
    assert wire.sends == 0
    assert not guard.held and not session.open


@pytest.mark.asyncio
@pytest.mark.parametrize("uncertain", [False, True])
async def test_confirm_and_duplicate_trigger_cannot_cause_a_second_send(
    monkeypatch, uncertain
):
    intent, request, forwarder, store, control, wire, guard, session = setup_send(
        monkeypatch, raises=uncertain
    )

    async def avg(_symbol):
        return Decimal("1")

    async def cooldown(_symbol):
        return False

    path = UpbitGatewayPath(
        store=store,
        kill_switch=control,
        shadow_forwarder=FakeShadowForwarder(),
        live_forwarder=forwarder,
        avg_price_reader=avg,
        cooldown_reader=cooldown,
        account_ref=lambda: intent.plan_account_ref,
        environment=ENV,
        clock=lambda: NOW,
    )
    gateway = IntentGateway(
        store=MemoryGatewayStore(),
        forwarders={},
        kill_switch=control,
        upbit=path,
        environment=ENV,
        clock=lambda: NOW,
    )
    refused = await gateway.handle(request, confirm=False)
    assert refused.reason == "confirm_required" and wire.sends == 0
    first = await gateway.handle(request, confirm=True)
    second = await gateway.handle(request, confirm=True)
    assert first.status == ("uncertain" if uncertain else "accepted")
    assert second.status == first.status and second.replayed
    assert wire.sends == 1 and not guard.held and not session.open


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ("paused", Refusal.STRATEGY_NOT_LIVE),
        ("unavailable", Refusal.STRATEGY_UNAVAILABLE),
    ],
)
async def test_plan_reservation_checks_registry_under_the_plan_guard(
    monkeypatch, state, expected
):
    intent = snapshot_of_upbit_level_plan(
        UpbitLevelPlanIntentV3.model_validate(upbit_plan_intent())
    )
    events = []

    async def plan_lock(*args):
        events.append("plan")
        return None

    async def strategy(*args, **kwargs):
        events.append("registry")
        assert kwargs["market"] == "upbit"
        if state == "unavailable":
            raise OSError("unreadable")
        return False

    monkeypatch.setattr(plan_binding, "decide_under_lock", plan_lock)
    monkeypatch.setattr(live_authority, "check_live_strategy", strategy)
    guard = plan_binding.SqlPlanGuard(lambda: None)
    assert await guard.at_reservation(object(), intent, "submit") is expected
    assert events == ["plan", "registry"]


def reduce_siblings():
    data = upbit_plan_intent()
    data["side"] = "sell"
    data["inventory"] = {
        "position_at_authorization": "0.02000000",
        "min_position_after": "0.01000000",
        "max_position_after": "0.02000000",
    }
    data["level_plan"].update(
        side="reduce", invalidation_price_krw=None, leg="target", delivery="trigger"
    )
    target = snapshot_of_upbit_level_plan(UpbitLevelPlanIntentV3.model_validate(data))
    sibling = replace(target, intent_id=uuid4(), level_plan_leg="stop")
    child = ChildSnapshot(
        child_id=1,
        idempotency_key="lps:stop-filled",
        request_digest="digest",
        action="submit",
        target_idempotency_key=None,
        quantity=None,
        quantity_decimal=Decimal("0.01000000"),
        limit_price_krw=100_000_000,
        state=ChildState.ACCEPTED,
        refusal_reason=None,
        broker_order_id="stop-order",
        result=None,
        created_at=NOW,
    )
    return target, sibling, child


class ReduceSession(Session):
    """The real SQL facts with a fake journal and broker/ledger evidence."""

    def __init__(self, sibling, child):
        super().__init__()
        self.sibling = SimpleNamespace(id=sibling.intent_id, snapshot=sibling)
        self.child = child

    async def scalar(self, statement):
        return Decimal("0.01000000")  # The bound plan's approved reduce quantity.

    async def scalars(self, statement):
        description = statement.column_descriptions[0]
        if description["name"] == "id":
            return [self.sibling.id]
        if description["name"] == "ExecutionIntent":
            return [self.sibling]
        if description["name"] == "ExecutionChildRequest":
            return [self.child]
        raise AssertionError(str(statement))

    async def get(self, model, identity):
        assert identity == self.sibling.id
        return self.sibling


def wire_reduce_facts(monkeypatch, session, fill):
    from app.services.execution_intent_gateway import store

    async def lock(*args):
        return None

    async def latest(*args):
        return 4

    async def settled(_session, _intent, children):
        return {child.idempotency_key: Decimal(fill) for child in children}

    monkeypatch.setattr(plan_binding, "lock_plan_row", lock)
    monkeypatch.setattr(plan_binding.SqlPlanFacts, "latest_change_seq", latest)
    monkeypatch.setattr(level_plan_source, "upbit_settled_in_session", settled)
    monkeypatch.setattr(store, "_intent_snapshot", lambda row: row.snapshot)
    monkeypatch.setattr(store, "_child_snapshot", lambda row: row)
    return plan_binding.SqlPlanFacts(plan_binding.KisMockLedgerSettlement())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("filled", "authorized", "expected"),
    [
        ("0.01000000", "0.01000000", Refusal.QUANTITY_CAP_EXCEEDED),
        ("0.00300000", "0.01000000", Refusal.QUANTITY_CAP_EXCEEDED),
        ("0.00300000", "0.00700000", None),
        ("0", "0.01000000", None),
    ],
)
async def test_reduce_legs_share_the_original_plan_quantity(
    monkeypatch, filled, authorized, expected
):
    target, sibling, child = reduce_siblings()
    target = replace(target, max_quantity_decimal=Decimal(authorized))
    session = ReduceSession(sibling, child)
    facts = wire_reduce_facts(monkeypatch, session, filled)
    assert (
        await plan_binding.decide_under_lock(session, facts, target, "submit")
        is expected
    )


@pytest.mark.asyncio
async def test_preissued_reduce_leg_does_not_send_after_sibling_fills(monkeypatch):
    target, sibling, child = reduce_siblings()
    session = ReduceSession(sibling, child)
    facts = wire_reduce_facts(monkeypatch, session, "0.01000000")
    _, request, forwarder, _, _, _, _, _ = setup_send(monkeypatch)
    # setup_send replaces the SQL latest-version read only on the source, while
    # the guard below uses the real SqlPlanFacts and journal checks.
    guard = plan_binding.SqlPlanGuard(lambda: session, facts=facts)
    forwarder._plan_guard = guard
    sent = []

    async def broker(**kwargs):
        sent.append(kwargs)
        return {"success": True}

    monkeypatch.setattr(order_execution, "_place_order_impl", broker)
    request = request.model_copy(update={"intent_id": target.intent_id})
    result = await forwarder.submit(target, request, child_id=2)
    assert result.not_sent_reason == "quantity_cap_exceeded"
    assert sent == []


@pytest.mark.asyncio
async def test_real_upbit_store_checks_authority_after_replay_and_before_broker_reads(
    monkeypatch,
):
    intent = snapshot_of_upbit_level_plan(
        UpbitLevelPlanIntentV3.model_validate(upbit_plan_intent())
    )
    request = UpbitSubmitChild(
        action="submit",
        intent_id=intent.intent_id,
        idempotency_key="lps:reserve-test",
        quantity_decimal="0.01000000",
        limit_price_krw=100_000_000,
    )
    events = []

    class Result:
        def first(self):
            return (None, None)

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def execute(self, *args):
            return Result()

        async def scalar(self, *args):
            return object()

        async def scalars(self, *args):
            return []

        async def rollback(self):
            events.append("rollback")

        def add(self, row):
            self.row = row

        async def flush(self):
            self.row.id = 1
            self.row.created_at = NOW

        async def commit(self):
            events.append("commit")

    class RefusingGuard:
        async def at_reservation(self, session, bound, action):
            events.append("registry")
            return Refusal.STRATEGY_NOT_LIVE

    async def lock(*args):
        return None

    async def no_shadow(*args):
        return False

    async def absent(*args):
        return None

    async def broker_read():
        raise AssertionError("a refused strategy reached a broker read")

    monkeypatch.setattr(upbit_store, "lock_child_key", lock)
    monkeypatch.setattr(upbit_store, "shadow_child_key_exists", no_shadow)
    monkeypatch.setattr(upbit_store, "_intent_snapshot", lambda row: intent)
    store = upbit_store.UpbitGatewayStore(FakeSession, plan_guard=RefusingGuard())
    monkeypatch.setattr(store, "_child_by_key", absent)
    first = await store.reserve(
        request,
        request_digest="digest",
        decide=lambda *args: None,
        now_fn=lambda: NOW,
        before_decide=broker_read,
    )
    assert first.decision.refusal is Refusal.STRATEGY_NOT_LIVE
    assert events == ["registry", "commit"]

    async def existing(*args):
        return first.child

    monkeypatch.setattr(store, "_child_by_key", existing)
    events.clear()
    replay = await store.reserve(
        request,
        request_digest="digest",
        decide=lambda *args: None,
        now_fn=lambda: NOW,
        before_decide=broker_read,
    )
    assert not replay.is_new and replay.child == first.child
    assert events == ["rollback"]


def test_plan_child_preserves_the_locked_order_cap_and_tick_check():
    intent = snapshot_of_upbit_level_plan(
        UpbitLevelPlanIntentV3.model_validate(upbit_plan_intent())
    )
    reads = AccountReads(
        kill_mode=KillMode.ACTIVE,
        live_enabled=True,
        account_ref=intent.plan_account_ref,
    )
    too_large = UpbitSubmitChild(
        action="submit",
        intent_id=intent.intent_id,
        idempotency_key="lps:large-test",
        quantity_decimal="0.10000000",
        limit_price_krw=100_000_000,
    )
    decision = decide_upbit_child(
        too_large, intent=intent, children=[], facts=facts(now=NOW), reads=reads
    )
    assert decision.refusal is Refusal.LOCKED_ENVELOPE_CAP_EXCEEDED
    off_tick = too_large.model_copy(
        update={"quantity_decimal": "0.01000000", "limit_price_krw": 100_000_001}
    )
    decision = decide_upbit_child(
        off_tick, intent=intent, children=[], facts=facts(now=NOW), reads=reads
    )
    assert decision.refusal is Refusal.PRICE_OFF_TICK
