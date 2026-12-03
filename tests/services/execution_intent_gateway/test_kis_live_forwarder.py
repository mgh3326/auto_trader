"""The KR live forwarder refuses stale authority before the mutation edge."""

from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.schemas.execution_intent import CancelChild, SubmitChild
from app.services.execution_intent_gateway import kis_live_forwarder as live
from app.services.execution_intent_gateway.live_authority import KIS_LIVE_ENABLED_ENV
from app.services.kis_mock_runner.control import KillMode
from tests.services.execution_intent_gateway.support import (
    NOW,
    FakeKillSwitch,
    intent_snapshot,
)


class Registry:
    def __init__(self):
        self.stage = "live"
        self.reads = 0
        self.open = 0

    def session(self):
        return Session(self)


class Session:
    def __init__(self, registry):
        self.registry = registry

    async def __aenter__(self):
        self.registry.open += 1
        return self

    async def __aexit__(self, *args):
        self.registry.open -= 1

    async def rollback(self):
        pass

    async def scalar(self, statement):
        return "read committed"

    async def execute(self, statement, params):
        if "SELECT strategy_id" in str(statement):
            self.registry.reads += 1
            return SimpleNamespace(
                first=lambda: ("level_plan.v1", self.registry.stage, ["kr"])
            )
        return SimpleNamespace(first=lambda: None)


@pytest.fixture
def setup(monkeypatch):
    from app.mcp_server.tooling import orders_kis_variants

    monkeypatch.setattr(
        orders_kis_variants,
        "_check_toss_warnings_for_kis_buy",
        AsyncMock(return_value=SimpleNamespace(ok=True)),
    )
    registry = Registry()
    kill = FakeKillSwitch()
    env = {KIS_LIVE_ENABLED_ENV: "true"}
    account = "a" * 64
    intent = intent_snapshot(
        account="kis_live",
        schema_version=3,
        strategy="level_plan.v1",
        level_plan_id=1,
        venue="krx",
        plan_venue="KRX",
        plan_session="krx_regular",
        plan_account_ref=account,
        expires_at=NOW + timedelta(hours=1),
    )
    request = SubmitChild(
        action="submit",
        intent_id=intent.intent_id,
        idempotency_key="submit-key-1",
        quantity=10,
        limit_price_krw=70000,
    )
    owner = live.KisLiveForwarder(
        session_factory=registry.session,
        kill_switch=kill,
        journal=None,
        environment=env,
        clock=lambda: NOW,
        account_ref=lambda: account,
    )
    monkeypatch.setattr(owner, "session_allowed", AsyncMock(return_value=True))
    monkeypatch.setattr(owner, "_clock_in_session", lambda _: True)
    monkeypatch.setattr(live, "_wire_account_ref", lambda: (account, "SOR"))
    return SimpleNamespace(
        registry=registry,
        kill=kill,
        env=env,
        intent=intent,
        request=request,
        owner=owner,
        account=account,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 400, 429])
async def test_proven_broker_rejection_does_not_remain_uncertain(
    setup, monkeypatch, status
):
    from app.mcp_server.tooling import order_execution

    async def order(**kwargs):
        if kwargs["dry_run"]:
            return {"success": True, "approval_hash": "approved"}
        await kwargs["pre_send_hook"]()
        tracker = kwargs["send_outcome"]
        tracker.mark_dispatched()
        tracker.mark_http_response(status)
        if status == 200:
            tracker.mark_provider_rejected()  # rt_cd != 0 in a successful HTTP response
        raise RuntimeError("broker rejected")

    monkeypatch.setattr(order_execution, "_place_order_impl", order)
    result = await setup.owner.submit(setup.intent, setup.request)
    assert result.not_sent_reason == "broker_rejected"


@pytest.mark.asyncio
async def test_no_dispatch_after_edge_is_proven_not_sent(setup, monkeypatch):
    from app.mcp_server.tooling import order_execution

    async def order(**kwargs):
        if kwargs["dry_run"]:
            return {"success": True, "approval_hash": "approved"}
        await kwargs["pre_send_hook"]()
        raise RuntimeError("before HTTP dispatch")

    monkeypatch.setattr(order_execution, "_place_order_impl", order)
    result = await setup.owner.submit(setup.intent, setup.request)
    assert result.not_sent_reason == "lower_guard_refused"


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["server_error", "conflicting_order_id"])
async def test_ambiguous_or_conflicting_broker_response_stays_uncertain(
    setup, monkeypatch, case
):
    from app.mcp_server.tooling import order_execution

    async def order(**kwargs):
        if kwargs["dry_run"]:
            return {"success": True, "approval_hash": "approved"}
        await kwargs["pre_send_hook"]()
        tracker = kwargs["send_outcome"]
        tracker.mark_dispatched()
        tracker.mark_http_response(500 if case == "server_error" else 200)
        tracker.mark_provider_rejected()
        return {
            "success": False,
            "order_id": "123" if case == "conflicting_order_id" else None,
        }

    monkeypatch.setattr(order_execution, "_place_order_impl", order)
    result = await setup.owner.submit(setup.intent, setup.request)
    assert not result.accepted and result.not_sent_reason is None


@pytest.mark.asyncio
async def test_krx_buy_applies_existing_toss_warning_guard(setup, monkeypatch):
    from app.mcp_server.tooling import order_execution, orders_kis_variants

    warning = AsyncMock(return_value=SimpleNamespace(ok=False))
    order = AsyncMock()
    monkeypatch.setattr(
        orders_kis_variants, "_check_toss_warnings_for_kis_buy", warning
    )
    monkeypatch.setattr(order_execution, "_place_order_impl", order)
    result = await setup.owner.submit(setup.intent, setup.request)
    assert result.not_sent_reason == "lower_guard_refused"
    warning.assert_awaited_once_with(setup.intent.symbol)
    order.assert_not_awaited()


@pytest.mark.asyncio
async def test_accepted_order_survives_registry_session_cleanup_failure(
    setup, monkeypatch
):
    from app.mcp_server.tooling import order_execution

    class BrokenRollback(Session):
        async def rollback(self):
            raise RuntimeError("connection lost during cleanup")

        async def invalidate(self):
            self.invalidated = True

    sessions = [Session(setup.registry), BrokenRollback(setup.registry)]
    broken = sessions[-1]
    setup.owner.session_factory = lambda: sessions.pop(0)

    async def order(**kwargs):
        if kwargs["dry_run"]:
            return {"success": True, "approval_hash": "approved"}
        await kwargs["pre_send_hook"]()
        return {"success": True, "broker_status": "accepted", "order_id": "123"}

    monkeypatch.setattr(order_execution, "_place_order_impl", order)
    result = await setup.owner.submit(setup.intent, setup.request)
    assert result.accepted and result.broker_order_id == "123"
    assert broken.invalidated and setup.registry.open == 0


@pytest.mark.asyncio
async def test_accepted_order_survives_registry_context_exit_failure(
    setup, monkeypatch
):
    from app.mcp_server.tooling import order_execution

    class BrokenExit(Session):
        async def __aexit__(self, *args):
            await super().__aexit__(*args)
            raise RuntimeError("connection lost during close")

        async def invalidate(self):
            self.invalidated = True

    sessions = [Session(setup.registry), BrokenExit(setup.registry)]
    broken = sessions[-1]
    setup.owner.session_factory = lambda: sessions.pop(0)

    async def order(**kwargs):
        if kwargs["dry_run"]:
            return {"success": True, "approval_hash": "approved"}
        await kwargs["pre_send_hook"]()
        return {"success": True, "broker_status": "accepted", "order_id": "123"}

    monkeypatch.setattr(order_execution, "_place_order_impl", order)
    result = await setup.owner.submit(setup.intent, setup.request)
    assert result.accepted and result.broker_order_id == "123"
    assert broken.invalidated and setup.registry.open == 0


@pytest.mark.asyncio
async def test_live_order_keeps_registry_lock_through_send_and_records_actual_route(
    setup, monkeypatch
):
    from app.mcp_server.tooling import order_execution

    async def order(**kwargs):
        if kwargs["dry_run"]:
            return {"success": True, "approval_hash": "approved"}
        await kwargs["pre_send_hook"]()
        assert setup.registry.open == 1
        return {"success": True, "broker_status": "accepted", "order_id": "123"}

    monkeypatch.setattr(order_execution, "_place_order_impl", order)
    result = await setup.owner.submit(setup.intent, setup.request)
    assert result.accepted and result.broker_order_id == "123"
    assert result.result["requested_venue"] == "SOR"
    assert setup.registry.reads == 2
    assert setup.registry.open == 0


@pytest.mark.asyncio
async def test_pause_after_preview_refuses_at_edge_before_broker_send(
    setup, monkeypatch
):
    from app.mcp_server.tooling import order_execution

    sent = []

    async def order(**kwargs):
        if kwargs["dry_run"]:
            setup.registry.stage = "paused"
            return {"success": True, "approval_hash": "approved"}
        await kwargs["pre_send_hook"]()
        sent.append(True)
        return {}

    monkeypatch.setattr(order_execution, "_place_order_impl", order)
    result = await setup.owner.submit(setup.intent, setup.request)
    assert result.not_sent_reason == "strategy_not_live"
    assert sent == []
    assert setup.registry.open == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "condition,reason",
    [
        ("disabled", "kis_live_disabled"),
        ("paused", "strategy_not_live"),
        ("account", "account_mismatch"),
        ("kill", "submissions_killed"),
        ("session", "session_closed"),
        ("cap", "stage_one_cap_exceeded"),
    ],
)
async def test_preflight_refusals_never_enter_order_service(
    setup, monkeypatch, condition, reason
):
    from app.mcp_server.tooling import order_execution

    called = AsyncMock()
    monkeypatch.setattr(order_execution, "_place_order_impl", called)
    if condition == "disabled":
        setup.env.clear()
    elif condition == "paused":
        setup.registry.stage = "paused"
    elif condition == "account":
        setup.owner.account_ref = lambda: "b" * 64
    elif condition == "kill":
        setup.kill.mode = KillMode.GLOBAL_FREEZE
    elif condition == "session":
        setup.owner.session_allowed.return_value = False
    else:
        setup.request = setup.request.model_copy(update={"quantity": 100})
    result = await setup.owner.submit(setup.intent, setup.request)
    assert result.not_sent_reason == reason
    called.assert_not_awaited()
    if condition in {"disabled", "paused", "account", "kill", "cap"}:
        setup.owner.session_allowed.assert_not_awaited()


@pytest.mark.asyncio
async def test_session_closing_during_kill_read_refuses_before_send(setup, monkeypatch):
    from app.mcp_server.tooling import order_execution

    async def order(**kwargs):
        if kwargs["dry_run"]:
            return {"success": True, "approval_hash": "approved"}
        await kwargs["pre_send_hook"]()
        raise AssertionError("a closed session cannot send")

    monkeypatch.setattr(order_execution, "_place_order_impl", order)
    monkeypatch.setattr(setup.owner, "_clock_in_session", lambda _: False)
    result = await setup.owner.submit(setup.intent, setup.request)
    assert result.not_sent_reason == "session_closed"


@pytest.mark.asyncio
async def test_cancel_ignores_strategy_and_kill_but_checks_actual_account(
    setup, monkeypatch
):
    from app.mcp_server.tooling import orders_modify_cancel
    from app.services.execution_intent_gateway.decisions import ChildState

    setup.registry.stage = "paused"
    setup.kill.mode = KillMode.GLOBAL_FREEZE
    target = SimpleNamespace(
        idempotency_key="submit-key-1",
        action="submit",
        state=ChildState.ACCEPTED,
        broker_order_id="123",
        quantity=10,
        limit_price_krw=70000,
        created_at=NOW,
    )
    setup.owner.journal = SimpleNamespace(
        read_intent_journal=AsyncMock(return_value=SimpleNamespace(children=[target]))
    )
    monkeypatch.setattr(live, "_regular_order_is_open", AsyncMock(return_value=True))
    calls = []

    async def cancel(**kwargs):
        await kwargs["pre_send_hook"]()
        calls.append(True)
        return {"success": True}

    monkeypatch.setattr(orders_modify_cancel, "cancel_order_impl", cancel)
    request = CancelChild(
        action="cancel",
        intent_id=setup.intent.intent_id,
        idempotency_key="cancel-key-1",
        target_idempotency_key="submit-key-1",
    )
    result = await setup.owner.cancel(setup.intent, request, broker_order_id="123")
    assert result.accepted and calls == [True]
    assert setup.registry.reads == 0 and setup.kill.reads == 0
    monkeypatch.setattr(live, "_wire_account_ref", lambda: ("b" * 64, "SOR"))
    result = await setup.owner.cancel(setup.intent, request, broker_order_id="123")
    assert result.not_sent_reason == "account_mismatch" and calls == [True]


@pytest.mark.asyncio
async def test_failure_after_edge_is_uncertain_not_proven_unsent(setup, monkeypatch):
    from app.mcp_server.tooling import order_execution

    async def order(**kwargs):
        if kwargs["dry_run"]:
            return {"success": True, "approval_hash": "approved"}
        await kwargs["pre_send_hook"]()
        kwargs["send_outcome"].mark_dispatched()
        raise TimeoutError()

    monkeypatch.setattr(order_execution, "_place_order_impl", order)
    with pytest.raises(TimeoutError):
        await setup.owner.submit(setup.intent, setup.request)
    assert setup.registry.open == 0


@pytest.mark.asyncio
async def test_nxt_uses_existing_p2_dispatch_and_exact_entry_quantity(
    setup, monkeypatch
):
    from app.core.config import settings
    from app.mcp_server.tooling import order_execution, orders_kis_variants
    from app.services.kis_live_p2_dispatch import (
        GATE,
        current_pilot_dispatch,
        pilot_send_hook,
    )

    monkeypatch.setattr(settings, "order_approval_hash_mode", "required")
    monkeypatch.setattr(
        orders_kis_variants,
        "_check_toss_warnings_for_kis_buy",
        AsyncMock(return_value=SimpleNamespace(ok=True)),
    )
    monkeypatch.setenv(GATE, "true")
    setup.env[GATE] = "true"
    setup.intent = replace(
        setup.intent, venue="nxt", plan_venue="NXT", plan_session="nxt_pre"
    )
    setup.request = setup.request.model_copy(update={"quantity": 14})
    monkeypatch.setattr(live, "_wire_account_ref", lambda: (setup.account, "NXT"))
    calls = []

    async def order(**kwargs):
        calls.append(kwargs["dry_run"])
        if kwargs["dry_run"]:
            return {"success": True, "approval_hash": "approved"}
        dispatch = current_pilot_dispatch(
            symbol="005930",
            side="buy",
            quantity=14,
            price=70000,
            is_mock=False,
            account_ref=setup.account,
        )
        assert dispatch is not None
        await pilot_send_hook(dispatch, None)()
        return {
            "success": True,
            "broker_status": "accepted",
            "order_id": "123",
            "krx_fwdg_ord_orgno": "10",
        }

    monkeypatch.setattr(order_execution, "_place_order_impl", order)
    result = await setup.owner.submit(setup.intent, setup.request)
    assert result.accepted and result.result["requested_venue"] == "NXT"
    assert calls == [True, False]
    calls.clear()
    short = setup.request.model_copy(update={"quantity": 13})
    result = await setup.owner.submit(setup.intent, short)
    assert result.not_sent_reason == "stage_one_cap_exceeded" and calls == []


@pytest.mark.asyncio
async def test_nxt_cancel_keeps_original_p2_order_terms_even_after_pause(
    setup, monkeypatch
):
    from app.services import kis_live_p2_adapter
    from app.services.execution_intent_gateway.decisions import ChildState

    intent = replace(
        setup.intent, venue="nxt", plan_venue="NXT", plan_session="nxt_pre"
    )
    setup.registry.stage = "paused"
    setup.kill.mode = KillMode.GLOBAL_FREEZE
    monkeypatch.setattr(live, "_wire_account_ref", lambda: (setup.account, "NXT"))
    target = SimpleNamespace(
        idempotency_key="submit-key-1",
        action="submit",
        state=ChildState.ACCEPTED,
        broker_order_id="123",
        quantity=14,
        limit_price_krw=70000,
        result={"krx_fwdg_ord_orgno": "10"},
        created_at=NOW,
    )
    setup.owner.journal = SimpleNamespace(
        read_intent_journal=AsyncMock(return_value=SimpleNamespace(children=[target]))
    )
    seen = []

    async def cancel(**kwargs):
        seen.append((kwargs["quantity"], kwargs["price"], kwargs["identity"].branch_no))
        await kwargs["before_send"]()
        return {"odno": "cancel-123"}

    monkeypatch.setattr(kis_live_p2_adapter, "cancel", cancel)
    request = CancelChild(
        action="cancel",
        intent_id=intent.intent_id,
        idempotency_key="cancel-key-1",
        target_idempotency_key="submit-key-1",
    )
    result = await setup.owner.cancel(intent, request, broker_order_id="123")
    assert result.accepted and seen == [(14, 70000, "10")]
    assert setup.registry.reads == 0 and setup.kill.reads == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change,expected",
    [
        ({}, True),
        ({"pdno": "000660"}, False),
        ({"ord_unpr": "71000"}, False),
        ({"ord_qty": "11"}, False),
        ({"sll_buy_dvsn_cd": "01"}, False),
    ],
)
async def test_regular_cancel_requires_matching_broker_order_terms(
    setup, monkeypatch, change, expected
):
    from app.services.brokers import kis

    row = {
        "odno": "123",
        "pdno": "005930",
        "sll_buy_dvsn_cd": "02",
        "ord_qty": "10",
        "ord_unpr": "70000",
    } | change
    client = SimpleNamespace(inquire_korea_orders=AsyncMock(return_value=[row]))
    monkeypatch.setattr(kis, "KISClient", lambda: client)
    assert await live._regular_order_is_open(setup.intent, "123", 10, 70000) is expected


def test_served_gateway_wires_kis_live_to_the_kr_kill_row():
    from app.routers.execution_intent_gateway import get_intent_gateway

    gateway = get_intent_gateway()
    forwarder = gateway._forwarders["kis_live"]
    assert isinstance(forwarder, live.KisLiveForwarder)
    assert forwarder.kill_switch is gateway._live_kill_switch
    assert forwarder.kill_switch._account == "kis_live_kr"


@pytest.mark.asyncio
async def test_pause_after_reservation_refuses_once_without_sending(setup, monkeypatch):
    from app.mcp_server.tooling import order_execution
    from app.services.execution_intent_gateway.decisions import ChildState
    from app.services.execution_intent_gateway.gateway import IntentGateway
    from tests.services.execution_intent_gateway.support import (
        ENABLED,
        MemoryGatewayStore,
    )
    from tests.services.execution_intent_gateway.test_live_kis_gateway import (
        PassingPlanGuard,
    )

    sent = []

    async def order(**kwargs):
        if kwargs["dry_run"]:
            setup.registry.stage = "paused"
            return {"success": True, "approval_hash": "approved"}
        await kwargs["pre_send_hook"]()
        sent.append(True)
        return {"success": True, "broker_status": "accepted", "order_id": "123"}

    monkeypatch.setattr(order_execution, "_place_order_impl", order)
    store = MemoryGatewayStore(setup.intent)
    gateway = IntentGateway(
        store=store,
        forwarders={"kis_live": setup.owner},
        kill_switch=FakeKillSwitch(),
        live_kill_switch=setup.kill,
        environment=ENABLED | setup.env,
        clock=lambda: NOW,
        plan_guard=PassingPlanGuard(),
    )
    first = await gateway.handle(setup.request, confirm=True)
    second = await gateway.handle(setup.request, confirm=True)
    assert first.status == second.status == "refused"
    assert first.reason == second.reason == "strategy_not_live"
    assert second.replayed and sent == []
    assert store.child(setup.request.idempotency_key).state is ChildState.NOT_SENT
