"""Upbit plan send authority and replay, with a fake transport and fake locks."""

import asyncio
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
    upbit_gateway,
    upbit_live_forwarder,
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
async def test_ack_releases_send_locks_before_ledger_checkout(monkeypatch):
    intent, request, forwarder, _, _, _, guard, session = setup_send(monkeypatch)
    events = []

    async def order(**kwargs):
        await kwargs["pre_send_hook"]()
        assert session.open and guard.held
        events.append("broker_ack")
        await kwargs["on_broker_completed"]({"uuid": "uuid-1"})
        assert not session.open and not guard.held
        events.append("ledger_checkout")
        return {"success": True, "broker_status": "accepted", "order_id": "uuid-1"}

    monkeypatch.setattr(order_execution, "_place_order_impl", order)
    result = await forwarder.submit(intent, request, child_id=1)
    assert result.accepted and result.broker_order_id == "uuid-1"
    assert events == ["broker_ack", "ledger_checkout"]


@pytest.mark.asyncio
async def test_ack_is_preserved_when_post_send_recording_fails(monkeypatch):
    intent, request, forwarder, _, _, _, guard, session = setup_send(monkeypatch)

    async def order(**kwargs):
        await kwargs["pre_send_hook"]()
        await kwargs["on_broker_completed"]({"uuid": "uuid-1"})
        raise TimeoutError("ledger unavailable")

    monkeypatch.setattr(order_execution, "_place_order_impl", order)
    result = await forwarder.submit(intent, request, child_id=1)
    assert result.accepted and result.broker_order_id == "uuid-1"
    assert not guard.held and not session.open


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_uuid", [None, False, 123, [], {}, " ", "x" * 65])
async def test_malformed_ack_never_proves_an_accepted_order(monkeypatch, bad_uuid):
    intent, request, forwarder, _, _, _, _, _ = setup_send(monkeypatch)

    async def order(**kwargs):
        await kwargs["pre_send_hook"]()
        await kwargs["on_broker_completed"]({"uuid": bad_uuid})
        raise TimeoutError("ledger unavailable")

    monkeypatch.setattr(order_execution, "_place_order_impl", order)
    result = await forwarder.submit(intent, request, child_id=1)
    assert not result.accepted and result.broker_order_id is None
    assert result.not_sent_reason is None


@pytest.mark.asyncio
async def test_caller_cancellation_after_ack_still_records_the_order(monkeypatch):
    intent, request, forwarder, store, control, _, _, _ = setup_send(monkeypatch)
    acknowledged = asyncio.Event()
    finish_broker_work = asyncio.Event()
    journaled = asyncio.Event()
    original_finish = store.finish

    async def finish(*args, **kwargs):
        result = await original_finish(*args, **kwargs)
        journaled.set()
        return result

    async def order(**kwargs):
        await kwargs["pre_send_hook"]()
        await kwargs["on_broker_completed"]({"uuid": "uuid-1"})
        acknowledged.set()
        await finish_broker_work.wait()
        return {"success": True, "broker_status": "accepted", "order_id": "uuid-1"}

    async def avg(_symbol):
        return Decimal("1")

    async def cooldown(_symbol):
        return False

    monkeypatch.setattr(store, "finish", finish)
    monkeypatch.setattr(order_execution, "_place_order_impl", order)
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
    caller = asyncio.create_task(path.handle(request))
    await asyncio.wait_for(acknowledged.wait(), 1)
    caller.cancel()
    outcome = await caller
    finish_broker_work.set()
    await asyncio.wait_for(journaled.wait(), 1)
    assert outcome.status == "accepted"
    assert store.child(request.idempotency_key).state is ChildState.ACCEPTED
    assert store.child(request.idempotency_key).broker_order_id == "uuid-1"


@pytest.mark.asyncio
async def test_caller_cancellation_before_the_send_does_not_send_later(monkeypatch):
    intent, request, forwarder, store, control, _, _, _ = setup_send(monkeypatch)
    preview_entered = asyncio.Event()
    release = asyncio.Event()
    sends = []

    async def order(**kwargs):
        preview_entered.set()
        await release.wait()
        await kwargs["pre_send_hook"]()
        sends.append(1)
        return {"success": True, "broker_status": "accepted", "order_id": "uuid-1"}

    async def avg(_symbol):
        return Decimal("1")

    async def cooldown(_symbol):
        return False

    monkeypatch.setattr(order_execution, "_place_order_impl", order)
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
    caller = asyncio.create_task(path.handle(request))
    await asyncio.wait_for(preview_entered.wait(), 1)
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    release.set()
    await asyncio.sleep(0)
    assert sends == []


@pytest.mark.asyncio
async def test_caller_cancellation_during_ack_journal_keeps_the_write(monkeypatch):
    intent, request, forwarder, store, control, _, _, _ = setup_send(monkeypatch)
    entered = asyncio.Event()
    release = asyncio.Event()
    recorded = asyncio.Event()
    original_finish = store.finish

    async def finish(*args, **kwargs):
        entered.set()
        await release.wait()
        result = await original_finish(*args, **kwargs)
        recorded.set()
        return result

    async def order(**kwargs):
        await kwargs["pre_send_hook"]()
        await kwargs["on_broker_completed"]({"uuid": "uuid-1"})
        return {"success": True, "broker_status": "accepted", "order_id": "uuid-1"}

    async def inputs(_symbol):
        return False

    monkeypatch.setattr(store, "finish", finish)
    monkeypatch.setattr(order_execution, "_place_order_impl", order)
    path = UpbitGatewayPath(
        store=store,
        kill_switch=control,
        shadow_forwarder=FakeShadowForwarder(),
        live_forwarder=forwarder,
        avg_price_reader=inputs,
        cooldown_reader=inputs,
        account_ref=lambda: intent.plan_account_ref,
        environment=ENV,
        clock=lambda: NOW,
    )
    caller = asyncio.create_task(path.handle(request))
    await asyncio.wait_for(entered.wait(), 1)
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    release.set()
    await asyncio.wait_for(recorded.wait(), 1)
    assert store.child(request.idempotency_key).state is ChildState.ACCEPTED
    assert store.child(request.idempotency_key).broker_order_id == "uuid-1"


@pytest.mark.asyncio
async def test_post_ack_ledger_can_use_a_two_connection_pool(monkeypatch):
    pool = asyncio.Semaphore(2)
    events = []

    class PoolSession:
        async def __aenter__(self):
            await pool.acquire()
            events.append("acquired")
            return self

        async def __aexit__(self, *args):
            pool.release()
            events.append("released")

        async def rollback(self):
            pass

    class PoolGuard:
        @asynccontextmanager
        async def pre_send(self, intent, action):
            async with PoolSession():
                yield None

    async def edge_check(gate):
        gate._cm = gate.owner._session_factory()
        gate._session = await gate._cm.__aenter__()
        return None

    async def place(**kwargs):
        await kwargs["pre_send_hook"]()
        events.append("ack")
        await kwargs["on_broker_completed"]({"uuid": "uuid-1"})
        async with PoolSession():
            events.append("ledger")
        return {"success": True, "broker_status": "accepted", "order_id": "uuid-1"}

    intent, request, forwarder, *_ = setup_send(monkeypatch)
    forwarder._session_factory = PoolSession
    forwarder._plan_guard = PoolGuard()
    monkeypatch.setattr(upbit_live_forwarder, "_PLAN_SEND_TIMEOUT", 0.1)
    monkeypatch.setattr(upbit_live_forwarder._PlanSendGate, "_check", edge_check)
    monkeypatch.setattr(order_execution, "_place_order_impl", place)
    result = await forwarder.submit(intent, request, child_id=1)
    assert result.accepted and result.broker_order_id == "uuid-1"
    assert events.index("ack") < events.index("ledger")
    assert pool._value == 2


@pytest.mark.asyncio
async def test_real_adapter_releases_both_connections_before_live_ledger(monkeypatch):
    from unittest.mock import AsyncMock

    from app.mcp_server.tooling import live_order_ledger, order_validation
    from app.services import decision_evidence

    pool = asyncio.Semaphore(2)
    events = []
    real_place = order_execution._place_order_impl
    intent, request, forwarder, *_ = setup_send(monkeypatch)
    intent = replace(intent, limit_price_krw=99_000_000)
    request = request.model_copy(update={"limit_price_krw": 99_000_000})
    monkeypatch.setattr(order_execution, "_place_order_impl", real_place)

    class PoolSession(Session):
        async def __aenter__(self):
            await pool.acquire()
            events.append("acquired")
            return await super().__aenter__()

        async def __aexit__(self, *args):
            await super().__aexit__(*args)
            pool.release()
            events.append("released")

    class PoolGuard:
        @asynccontextmanager
        async def pre_send(self, intent, action):
            async with PoolSession():
                yield None

    class Reader:
        def __init__(self, session, *, prove_send_lock=False):
            self.session = session

        async def current(self, strategy):
            return live_authority.StrategyStage(strategy, "live", ["upbit"])

        async def send_lock_still_owned(self, strategy, **kwargs):
            return self.session.open

    async def execute(**kwargs):
        await kwargs["pre_send_hook"]()
        assert kwargs["price"] == 99_000_000
        assert kwargs["prevalidated_wire"] == PrevalidatedCryptoWire(
            price_krw=99_000_000, volume=Decimal("0.01000000")
        )
        events.append("ack")
        return {"uuid": "uuid-1", "market": "KRW-BTC"}

    async def save(**kwargs):
        events.append("ledger_wait")
        async with PoolSession():
            events.append("ledger_saved")
            return 1

    forwarder._session_factory = PoolSession
    forwarder._plan_guard = PoolGuard()
    monkeypatch.setattr(live_authority, "SqlStrategyReader", Reader)
    monkeypatch.setattr(upbit_live_forwarder, "_PLAN_SEND_TIMEOUT", 0.4)
    monkeypatch.setattr(order_execution, "_execute_order", execute)
    monkeypatch.setattr(order_execution, "_record_order_history", AsyncMock())
    monkeypatch.setattr(
        order_execution, "_fetch_current_price", AsyncMock(return_value=98_000_000.0)
    )
    monkeypatch.setattr(
        order_validation,
        "_fresh_best_ask_for_buy",
        AsyncMock(return_value=99_000_000.0),
    )
    monkeypatch.setattr(
        order_execution, "_check_balance_and_warn", AsyncMock(return_value=(None, None))
    )
    monkeypatch.setattr(
        order_execution,
        "evaluate_sector_concentration",
        AsyncMock(return_value={"verdict": "within"}),
    )
    monkeypatch.setattr(
        order_execution,
        "_get_crypto_trade_cooldown_service",
        lambda: SimpleNamespace(is_in_cooldown=AsyncMock(return_value=False)),
    )
    monkeypatch.setattr(order_execution.settings, "order_approval_hash_mode", "off")
    monkeypatch.setattr(
        decision_evidence,
        "begin_order_attempt",
        AsyncMock(side_effect=RuntimeError("disabled for test")),
    )
    monkeypatch.setattr(live_order_ledger, "_save_live_order_ledger", save)
    monkeypatch.setattr(live_order_ledger, "publish_place_time_forecast", AsyncMock())

    result = await forwarder.submit(intent, request, child_id=1)
    assert result.accepted and result.broker_order_id == "uuid-1"
    assert events == [
        "acquired",
        "acquired",
        "ack",
        "released",
        "released",
        "ledger_wait",
        "acquired",
        "ledger_saved",
        "released",
    ]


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
    changed = await gateway.handle(
        request.model_copy(update={"limit_price_krw": 99_000_000}), confirm=True
    )
    assert first.status == ("uncertain" if uncertain else "accepted")
    assert second.status == first.status and second.replayed
    assert (changed.status, changed.reason) == ("conflict", "idempotency_key_reused")
    assert wire.sends == 1 and not guard.held and not session.open


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("side", "reason"), [("sell", "avg_price_unproven"), ("buy", "cooldown_active")]
)
async def test_stalled_account_read_fails_closed_before_sending(
    monkeypatch, side, reason
):
    intent, _, forwarder, _, control, wire, _, _ = setup_send(monkeypatch)
    if side == "sell":
        intent = reduce_siblings()[0]
    store = MemoryUpbitStore(intent, facts=facts(now=NOW))

    async def stalled(_symbol):
        await asyncio.Event().wait()

    path = UpbitGatewayPath(
        store=store,
        kill_switch=control,
        shadow_forwarder=FakeShadowForwarder(),
        live_forwarder=forwarder,
        avg_price_reader=stalled,
        cooldown_reader=stalled,
        account_ref=lambda: intent.plan_account_ref,
        environment=ENV,
        clock=lambda: NOW,
    )
    monkeypatch.setattr(upbit_gateway, "_PLAN_READ_TIMEOUT", 0.01, raising=False)
    request = UpbitSubmitChild(
        action="submit",
        intent_id=intent.intent_id,
        idempotency_key="lps:stalled",
        quantity_decimal="0.01000000",
        limit_price_krw=100_000_000,
    )
    result = await asyncio.wait_for(path.handle(request), timeout=0.5)
    assert result.reason == reason
    assert wire.sends == 0


@pytest.mark.asyncio
async def test_reservation_reuses_its_single_pool_connection(monkeypatch):
    import inspect

    intent, request, _, _, _, _, _, _ = setup_send(monkeypatch)
    pool = asyncio.Semaphore(1)
    held_session = object()
    events = []

    class Store:
        async def read_intent(self, _):
            return intent

        async def reserve(self, _request, **kwargs):
            async with pool:
                before_decide = kwargs["before_decide"]
                if inspect.signature(before_decide).parameters:
                    await before_decide(held_session)
                else:
                    await before_decide()
                return upbit_store.UpbitReservation(
                    refusal_without_row=Refusal.LOWER_GUARD_REFUSED
                )

    class Kill:
        async def read(self):
            async with pool:
                events.append("initial")
                return SimpleNamespace(mode=KillMode.ACTIVE)

        async def read_for_send(self, session, *, account):
            assert session is held_session and account == "upbit_live"
            events.append("held_session")
            return SimpleNamespace(mode=KillMode.ACTIVE)

    async def inputs(_symbol):
        return False

    path = UpbitGatewayPath(
        store=Store(),
        kill_switch=Kill(),
        shadow_forwarder=object(),
        live_forwarder=object(),
        avg_price_reader=inputs,
        cooldown_reader=inputs,
        account_ref=lambda: intent.plan_account_ref,
        environment=ENV,
    )
    result = await asyncio.wait_for(path.handle(request), timeout=0.5)
    assert result.reason == "lower_guard_refused"
    assert events == ["initial", "held_session"]


@pytest.mark.asyncio
async def test_plan_average_reads_the_broker_account_without_a_db_projection(
    monkeypatch,
):
    from app.mcp_server.tooling import order_validation
    from app.services.execution_intent_gateway import (
        level_plan_funding_io,
        upbit_account_reads,
    )

    async def accounts(_fetch):
        return [{"currency": "BTC", "avg_buy_price": "25000000.12345678"}]

    async def unexpected_projection(*args):
        raise AssertionError("plan average attempted a nested DB checkout")

    monkeypatch.setattr(level_plan_funding_io, "_upbit_account_rows", accounts)
    monkeypatch.setattr(
        order_validation, "_get_holdings_for_order", unexpected_projection
    )
    assert await upbit_account_reads.upbit_plan_avg_buy_price("KRW-BTC") == Decimal(
        "25000000.12345678"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ("paused", Refusal.STRATEGY_NOT_LIVE),
        ("unavailable", OSError),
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
    if expected is OSError:
        # Raised to the store, whose handler rolls back and refuses without a row.
        with pytest.raises(OSError):
            await guard.at_reservation(object(), intent, "submit")
    else:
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

    async def broker_read(_session):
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

    class AllowingGuard:
        async def at_reservation(self, session, bound, action):
            events.append("registry")
            return None

    class StalledKill:
        async def read_for_send(self, session, *, account):
            await asyncio.Event().wait()

    async def unused(symbol):
        raise AssertionError("broker read after stalled kill lock")

    store._plan_guard = AllowingGuard()
    monkeypatch.setattr(store, "_child_by_key", absent)
    monkeypatch.setattr(upbit_gateway, "_PLAN_READ_TIMEOUT", 0.01)
    path = UpbitGatewayPath(
        store=store,
        kill_switch=StalledKill(),
        shadow_forwarder=object(),
        live_forwarder=object(),
        avg_price_reader=unused,
        cooldown_reader=unused,
        account_ref=lambda: intent.plan_account_ref,
        environment=ENV,
    )

    async def read_under_lock(session):
        await path._account_reads(request, intent, session=session)

    events.clear()
    stalled = await store.reserve(
        request,
        request_digest="digest",
        decide=lambda *args: None,
        now_fn=lambda: NOW,
        before_decide=read_under_lock,
    )
    assert stalled.refusal_without_row is Refusal.SUBMISSIONS_KILLED
    assert events == ["registry", "rollback"]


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


def test_upbit_plan_buy_cannot_change_the_issued_price():
    intent = snapshot_of_upbit_level_plan(
        UpbitLevelPlanIntentV3.model_validate(upbit_plan_intent())
    )
    reads = AccountReads(
        kill_mode=KillMode.ACTIVE,
        live_enabled=True,
        account_ref=intent.plan_account_ref,
    )
    child = UpbitSubmitChild(
        action="submit",
        intent_id=intent.intent_id,
        idempotency_key="lps:price-bound",
        quantity_decimal="0.01000000",
        limit_price_krw=99_000_000,
    )
    assert (
        decide_upbit_child(
            child, intent=intent, children=[], facts=facts(now=NOW), reads=reads
        ).refusal
        is Refusal.PRICE_OUTSIDE_BOUND
    )


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_plan_child_checks_actual_upbit_minimum_notional(side):
    intent = snapshot_of_upbit_level_plan(
        UpbitLevelPlanIntentV3.model_validate(upbit_plan_intent())
    )
    if side == "sell":
        intent = reduce_siblings()[0]
    reads = AccountReads(
        kill_mode=KillMode.ACTIVE,
        live_enabled=True,
        account_ref=intent.plan_account_ref,
        avg_buy_price=Decimal("1"),
    )
    child = UpbitSubmitChild(
        action="submit",
        intent_id=intent.intent_id,
        idempotency_key="lps:min-test",
        quantity_decimal="0.00004999",
        limit_price_krw=100_000_000,
    )
    decision = decide_upbit_child(
        child, intent=intent, children=[], facts=facts(now=NOW), reads=reads
    )
    assert decision.refusal is not None
    assert decision.refusal.value == "min_notional_not_met"
    exact_minimum = child.model_copy(update={"quantity_decimal": "0.00005000"})
    assert (
        decide_upbit_child(
            exact_minimum, intent=intent, children=[], facts=facts(now=NOW), reads=reads
        ).refusal
        is None
    )


def test_bootstrap_ddl_tolerates_columns_created_by_the_model() -> None:
    from tests import _schema_bootstrap as bootstrap

    statements = bootstrap._hk8500_upbit_level_intent_ddl()
    column = [s for s in statements if "cap_remaining_quantity_decimal numeric" in s]
    assert column and all("ADD COLUMN IF NOT EXISTS" in s for s in column)
    adds = [
        i
        for i, s in enumerate(statements)
        if "ADD CONSTRAINT ck_execution_intents_upbit_cap_remaining" in s
    ]
    drops = [
        i
        for i, s in enumerate(statements)
        if "DROP CONSTRAINT IF EXISTS ck_execution_intents_upbit_cap_remaining" in s
    ]
    assert len(adds) == 1 and len(drops) == 1 and drops[0] < adds[0]


@pytest.mark.asyncio
async def test_cancel_before_the_send_hook_is_a_proven_non_send(monkeypatch):
    intent, request, forwarder, *_ = setup_send(monkeypatch)
    entered = asyncio.Event()

    async def place(**kwargs):
        entered.set()
        await asyncio.sleep(60)  # e.g. a preview read, before the hook

    monkeypatch.setattr(order_execution, "_place_order_impl", place)
    task = asyncio.create_task(forwarder.submit(intent, request, child_id=1))
    await entered.wait()
    task.cancel()
    with pytest.raises(upbit_live_forwarder.PlanSendCancelledBeforeSend) as raised:
        await task
    assert raised.value.result.accepted is False
    assert raised.value.result.not_sent_reason is not None


@pytest.mark.asyncio
async def test_cancel_after_the_hook_passed_stays_unresolved(monkeypatch):
    intent, request, forwarder, *_ = setup_send(monkeypatch)
    entered = asyncio.Event()

    async def place(**kwargs):
        await kwargs["pre_send_hook"]()
        entered.set()
        await asyncio.sleep(60)  # the HTTP attempt is in flight

    monkeypatch.setattr(order_execution, "_place_order_impl", place)
    task = asyncio.create_task(forwarder.submit(intent, request, child_id=1))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.asyncio
async def test_cancel_during_cleanup_keeps_the_captured_ack(monkeypatch):
    intent, request, forwarder, *_ = setup_send(monkeypatch)
    cleanup_started = asyncio.Event()
    real_close = upbit_live_forwarder._PlanSendGate.close
    calls = 0

    async def slow_close(self):
        nonlocal calls
        calls += 1
        await real_close(self)
        if calls > 1:
            cleanup_started.set()
            await asyncio.sleep(60)

    async def place(**kwargs):
        await kwargs["pre_send_hook"]()
        await kwargs["on_broker_completed"]({"uuid": "uuid-ack"})
        raise RuntimeError("ledger write lost")

    monkeypatch.setattr(upbit_live_forwarder._PlanSendGate, "close", slow_close)
    monkeypatch.setattr(order_execution, "_place_order_impl", place)
    task = asyncio.create_task(forwarder.submit(intent, request, child_id=1))
    await cleanup_started.wait()
    task.cancel()
    result = await task
    assert result.accepted is True and result.broker_order_id == "uuid-ack"


@pytest.mark.asyncio
async def test_gateway_finishes_a_cancelled_unsent_child_then_cancels():
    from types import SimpleNamespace

    from app.services.execution_intent_gateway.upbit_live_forwarder import (
        ForwardResult,
    )

    finished = []

    class Store:
        async def finish(self, child_id, **kwargs):
            finished.append((child_id, kwargs["state"], kwargs["refusal_reason"]))
            return True

    class Live:
        async def submit(self, intent, request, *, child_id):
            raise upbit_live_forwarder.PlanSendCancelledBeforeSend(
                ForwardResult(
                    False,
                    None,
                    {"success": False},
                    not_sent_reason="lower_guard_refused",
                )
            )

    path = UpbitGatewayPath(
        store=Store(),
        kill_switch=None,
        shadow_forwarder=None,
        live_forwarder=Live(),
        avg_price_reader=None,
        cooldown_reader=None,
        clock=lambda: NOW,
    )
    intent = SimpleNamespace(execution_mode="live", schema_version=3)
    request = UpbitSubmitChild(
        action="submit",
        intent_id=uuid4(),
        idempotency_key="lps:cancel-test",
        quantity_decimal="0.01000000",
        limit_price_krw=100_000_000,
    )
    with pytest.raises(asyncio.CancelledError):
        await path._forward_and_record(
            request, intent, SimpleNamespace(child_id=7), SimpleNamespace()
        )
    assert finished == [(7, ChildState.NOT_SENT, "lower_guard_refused")]
