"""The KR live forwarder refuses stale authority before the mutation edge."""

import asyncio
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.schemas.execution_intent import AmendChild, CancelChild, SubmitChild
from app.services.brokers.kis.domestic_attempt import current_attempt
from app.services.execution_intent_gateway import kis_live_forwarder as live
from app.services.execution_intent_gateway.live_authority import KIS_LIVE_ENABLED_ENV
from app.services.kis_mock_runner.control import KillMode
from tests.services.execution_intent_gateway.support import (
    NOW,
    FakeKillSwitch,
    intent_snapshot,
)

_REAL_WIRE_TERMS = getattr(live, "_wire_terms", lambda: (None, None))
_REAL_WIRE_ACCOUNT_REF = live._wire_account_ref
_REAL_WIRE_CANCEL_IDENTITY = getattr(live, "_wire_cancel_identity", lambda: (None,) * 4)


class Registry:
    def __init__(self):
        self.stage = "live"
        self.reads = 0
        self.open = 0
        self.backend_pid = 101
        self.lock_held = True
        self.plan_version = 1
        self.plan_lock = asyncio.Lock()
        self.plan_lock_held = True
        self.statement_timeout_ms = 0
        self.idle_timeout_ms = 0
        self.transaction_timeout_ms = 0
        self.configured_timeouts = None

    def session(self):
        return Session(self)


class Session:
    def __init__(self, registry):
        self.registry = registry
        self.locks = []

    async def __aenter__(self):
        self.registry.open += 1
        return self

    async def __aexit__(self, *args):
        self.registry.open -= 1

    async def rollback(self):
        for lock in reversed(self.locks):
            lock.release()
        self.locks.clear()

    async def scalar(self, statement):
        return "read committed"

    async def execute(self, statement, params):
        if "FROM pg_settings" in str(statement):
            return SimpleNamespace(
                first=lambda: (
                    self.registry.statement_timeout_ms,
                    self.registry.idle_timeout_ms,
                    self.registry.transaction_timeout_ms,
                )
            )
        if "set_config('statement_timeout'" in str(statement):
            self.registry.configured_timeouts = params
            return SimpleNamespace(first=lambda: None)
        if "pg_locks" in str(statement):
            return SimpleNamespace(
                first=lambda: (
                    (
                        self.registry.backend_pid,
                        self.registry.lock_held,
                        self.registry.plan_lock_held,
                    )
                    if "plan_key" in params
                    else (self.registry.backend_pid, self.registry.lock_held)
                )
            )
        if "pg_advisory_xact_lock" in str(statement) and "7464" in str(statement):
            await self.registry.plan_lock.acquire()
            self.locks.append(self.registry.plan_lock)
            return SimpleNamespace(first=lambda: None)
        if "pg_advisory_xact_lock" in str(statement) and "pg_backend_pid" in str(
            statement
        ):
            return SimpleNamespace(first=lambda: (None, self.registry.backend_pid))
        if "max(plan_version)" in str(statement):
            return SimpleNamespace(scalar=lambda: self.registry.plan_version)
        if "SELECT strategy_id" in str(statement):
            self.registry.reads += 1
            return SimpleNamespace(
                first=lambda: ("level_plan.v1", self.registry.stage, ["kr"])
            )
        return SimpleNamespace(first=lambda: None)


class LiveKillSwitch(FakeKillSwitch):
    def __init__(self):
        super().__init__()
        self.row_lock = asyncio.Lock()

    async def read_for_send(self, session, *, account):
        assert account == "kis_live_kr"
        await self.row_lock.acquire()
        session.locks.append(self.row_lock)
        return await self.read()

    async def freeze(self):
        async with self.row_lock:
            self.mode = KillMode.GLOBAL_FREEZE


def _accepted_wire():
    attempt = current_attempt()
    attempt.dispatched()
    attempt.observe(200, {"rt_cd": "0"})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "statement_ms,idle_ms,transaction_ms,expected",
    [
        (0, 0, 0, {"statement": "15000ms", "idle": "30000ms"}),
        (4000, 20000, 20000, {"statement": "4000ms", "idle": "20000ms"}),
        (30000, 50000, 0, {"statement": "15000ms", "idle": "30000ms"}),
        (0, 12000, 0, None),
        (0, 0, 12000, None),
    ],
)
async def test_authority_transaction_fuses_never_relax_existing_timeouts(
    statement_ms, idle_ms, transaction_ms, expected
):
    registry = Registry()
    registry.statement_timeout_ms = statement_ms
    registry.idle_timeout_ms = idle_ms
    registry.transaction_timeout_ms = transaction_ms
    async with registry.session() as session:
        accepted = await live._arm_transaction_timeouts(session)
        await session.rollback()
    assert accepted is (expected is not None)
    assert registry.configured_timeouts == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "idle_ms,transaction_ms,allowed",
    [(0, 0, True), (70000, 70000, True), (62000, 0, False), (0, 62000, False)],
)
async def test_live_plan_guard_sets_safe_timeout_before_lock(
    setup, monkeypatch, idle_ms, transaction_ms, allowed
):
    from app.services.execution_intent_gateway import plan_binding

    setup.registry.idle_timeout_ms = idle_ms
    setup.registry.transaction_timeout_ms = transaction_ms
    decide = AsyncMock(return_value=None)
    monkeypatch.setattr(plan_binding, "decide_under_lock", decide)
    guard = plan_binding.SqlPlanGuard(setup.registry.session)
    if not allowed:
        with pytest.raises(RuntimeError, match="timeout is too short"):
            async with guard.pre_send(setup.intent, "submit"):
                pytest.fail("short idle timeout must fail closed")
        assert decide.await_count == 0
        return
    async with guard.pre_send(setup.intent, "submit") as refusal:
        assert refusal is None
        assert setup.registry.configured_timeouts == {
            "statement": "15000ms",
            "idle": f"{idle_ms or 75000}ms",
        }
        assert decide.await_count == 1


def _gateway_with_real_kis_transport(setup, monkeypatch, client, ledger_id=123):
    from app.mcp_server.tooling import kis_live_ledger, order_execution
    from app.services.brokers.kis import domestic_orders
    from app.services.execution_intent_gateway.gateway import IntentGateway
    from tests.services.execution_intent_gateway.support import (
        ENABLED,
        MemoryGatewayStore,
    )
    from tests.services.execution_intent_gateway.test_live_kis_gateway import (
        PassingPlanGuard,
    )
    from tests.test_kis_base_rate_limit import _FastRetryClient, _FastRetrySettings

    class WireSettings(_FastRetrySettings):
        kis_account_no = "12345678-90"

    class WireParent(_FastRetryClient):
        _hdr_base = {}

        @property
        def _settings(self):
            return WireSettings()

        async def _ensure_token(self):
            pass

        def _kis_url(self, path):
            return "https://kis.invalid" + path

    parent = WireParent()
    monkeypatch.setattr(
        parent,
        "_get_limiter",
        AsyncMock(return_value=SimpleNamespace(acquire=AsyncMock())),
    )
    monkeypatch.setattr(parent, "_ensure_client", AsyncMock(return_value=client))
    monkeypatch.setattr(
        parent,
        "_request_with_rate_limit_with_headers",
        parent._dispatch_rate_limited_with_headers,
    )
    domestic = domestic_orders.DomesticOrderClient(parent)
    monkeypatch.setattr(
        domestic_orders, "is_nxt_eligible", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(
        order_execution, "get_kr_security_type", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(order_execution, "_create_kis_client", lambda **_: domestic)
    monkeypatch.setattr(
        order_execution, "start_kis_live_shadow_witness", lambda **_: None
    )
    save_ledger = AsyncMock(return_value=ledger_id)
    monkeypatch.setattr(kis_live_ledger, "_save_kis_live_order_ledger", save_ledger)
    monkeypatch.setattr(kis_live_ledger, "publish_place_time_forecast", AsyncMock())

    async def place(**kwargs):
        if kwargs["dry_run"]:
            return {"success": True, "approval_hash": "approved"}
        wire = await order_execution._execute_kr_order(
            kwargs["symbol"],
            kwargs["side"],
            kwargs["order_type"],
            kwargs["quantity"],
            kwargs["price"],
            pre_send_hook=kwargs["pre_send_hook"],
            send_outcome=kwargs["send_outcome"],
        )
        return await kis_live_ledger._record_kis_live_order(
            normalized_symbol=kwargs["symbol"],
            market_type="equity_kr",
            side=kwargs["side"],
            order_type=kwargs["order_type"],
            dry_run_result={
                "price": kwargs["price"],
                "quantity": kwargs["quantity"],
                "estimated_value": kwargs["price"] * kwargs["quantity"],
            },
            execution_result=wire,
            reason=kwargs["reason"],
            exit_reason=None,
            thesis=kwargs["thesis"],
            strategy=kwargs["strategy"],
            target_price=None,
            stop_loss=None,
            min_hold_days=None,
            notes=None,
            indicators_snapshot=None,
            idempotency_key=kwargs["client_order_id"],
        )

    monkeypatch.setattr(order_execution, "_place_order_impl", place)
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
    return gateway, store, save_ledger


@pytest.fixture
def setup(monkeypatch):
    from app.mcp_server.tooling import orders_kis_variants

    monkeypatch.setattr(
        orders_kis_variants,
        "_check_toss_warnings_for_kis_buy",
        AsyncMock(return_value=SimpleNamespace(ok=True)),
    )
    registry = Registry()
    kill = LiveKillSwitch()
    env = {KIS_LIVE_ENABLED_ENV: "true"}
    account = "a" * 64
    intent = intent_snapshot(
        account="kis_live",
        schema_version=3,
        strategy="level_plan.v1",
        level_plan_id=1,
        plan_version=1,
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
    monkeypatch.setattr(live, "_wire_terms", lambda: (10, 70000), raising=False)
    monkeypatch.setattr(
        live,
        "_wire_cancel_identity",
        lambda: ("005930", "buy", "123", "10"),
        raising=False,
    )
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
@pytest.mark.parametrize("action", ["submit", "cancel", "amend"])
@pytest.mark.parametrize(
    "venue,plan_venue", [("nxt", "NXT"), ("nxt", "KRX"), ("krx", "NXT")]
)
async def test_nxt_mutation_is_refused_without_any_broker_call(
    setup, monkeypatch, action, venue, plan_venue
):
    from app.core.config import settings
    from app.mcp_server.tooling import order_execution
    from app.services import kis_live_p2_adapter
    from app.services.execution_intent_gateway.decisions import ChildState
    from app.services.kis_live_p2_dispatch import (
        GATE,
        current_pilot_dispatch,
        pilot_send_hook,
    )

    intent = replace(
        setup.intent, venue=venue, plan_venue=plan_venue, plan_session="nxt_pre"
    )
    setup.request = setup.request.model_copy(update={"quantity": 14})
    setup.owner.clock = lambda: NOW - timedelta(hours=1, minutes=40)
    setup.env[GATE] = "true"
    monkeypatch.setenv(GATE, "true")
    monkeypatch.setattr(settings, "order_approval_hash_mode", "required")
    monkeypatch.setattr(live, "_wire_account_ref", lambda: (setup.account, "NXT"))
    monkeypatch.setattr(live, "_wire_terms", lambda: (14, 70000))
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
    calls = []

    async def place(**kwargs):
        calls.append("preview" if kwargs["dry_run"] else "submit")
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
        await pilot_send_hook(dispatch, None)()
        _accepted_wire()
        return {"success": True, "broker_status": "accepted", "order_id": "123"}

    async def cancel(**kwargs):
        calls.append("cancel")
        await kwargs["before_send"]()
        _accepted_wire()
        return {"odno": "cancel-123"}

    monkeypatch.setattr(order_execution, "_place_order_impl", place)
    monkeypatch.setattr(kis_live_p2_adapter, "cancel", cancel)
    if action == "submit":
        result = await setup.owner.submit(intent, setup.request)
    elif action == "cancel":
        request = CancelChild(
            action="cancel",
            intent_id=intent.intent_id,
            idempotency_key="cancel-key-1",
            target_idempotency_key="submit-key-1",
        )
        result = await setup.owner.cancel(intent, request, broker_order_id="123")
    else:
        request = AmendChild(
            action="amend",
            intent_id=intent.intent_id,
            idempotency_key="amend-key-1",
            target_idempotency_key="submit-key-1",
            quantity=14,
            limit_price_krw=70000,
        )
        result = await setup.owner.amend(intent, request, broker_order_id="123")
    assert calls == []
    assert result.not_sent_reason == "venue_unavailable"


@pytest.mark.asyncio
async def test_nxt_refusal_is_journaled_and_same_key_replays(setup, monkeypatch):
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

    intent = replace(
        setup.intent,
        venue="nxt",
        plan_venue="NXT",
        plan_session="nxt_pre",
        max_quantity=14,
        max_notional_krw=980000,
        max_position_after=14,
    )
    request = setup.request.model_copy(update={"quantity": 14})
    broker = AsyncMock()
    monkeypatch.setattr(order_execution, "_place_order_impl", broker)
    store = MemoryGatewayStore(intent)
    gateway = IntentGateway(
        store=store,
        forwarders={"kis_live": setup.owner},
        kill_switch=FakeKillSwitch(),
        live_kill_switch=setup.kill,
        environment=ENABLED | setup.env,
        clock=lambda: NOW,
        plan_guard=PassingPlanGuard(),
    )
    first = await gateway.handle(request, confirm=True)
    replay = await gateway.handle(request, confirm=True)
    assert first.status == replay.status == "refused"
    assert first.reason == replay.reason == "venue_unavailable" and replay.replayed
    assert store.child(request.idempotency_key).state is ChildState.NOT_SENT
    broker.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,expected", [(200, "broker_rejected"), (400, None), (429, None)]
)
async def test_proven_broker_rejection_does_not_remain_uncertain(
    setup, monkeypatch, status, expected
):
    from app.mcp_server.tooling import order_execution

    async def order(**kwargs):
        if kwargs["dry_run"]:
            return {"success": True, "approval_hash": "approved"}
        await kwargs["pre_send_hook"]()
        attempt = current_attempt()
        attempt.dispatched()
        attempt.observe(status, {"rt_cd": "1", "msg_cd": "REJECT", "output": {}})
        raise RuntimeError("broker rejected")

    monkeypatch.setattr(order_execution, "_place_order_impl", order)
    result = await setup.owner.submit(setup.intent, setup.request)
    assert result.not_sent_reason == expected and not result.accepted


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
        attempt = current_attempt()
        attempt.dispatched()
        attempt.observe(
            500 if case == "server_error" else 200,
            {"rt_cd": "1", "msg_cd": "REJECT", "output": {"ODNO": "123"}},
        )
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
async def test_tick_adjustment_is_refused_at_the_prepared_wire(setup, monkeypatch):
    from app.mcp_server.tooling import order_execution
    from app.services.brokers.kis import domestic_orders
    from app.services.brokers.kis.pre_send import PreSendFreshnessError
    from tests.services.execution_intent_gateway.test_kis_live_transport_context import (
        Parent,
    )

    class WireParent(Parent):
        posts = 0

        async def _request_with_rate_limit(self, *args, **kwargs):
            await kwargs["pre_send_hook"]()
            self.posts += 1
            return {"rt_cd": "0", "output": {"ODNO": "123"}}

    parent = WireParent()
    domestic = domestic_orders.DomesticOrderClient(parent)
    monkeypatch.setattr(live, "_wire_terms", _REAL_WIRE_TERMS)
    monkeypatch.setattr(
        domestic_orders, "is_nxt_eligible", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(
        order_execution, "get_kr_security_type", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(order_execution, "_create_kis_client", lambda **_: domestic)
    gate = live._EdgeGate(
        setup.owner,
        replace(setup.intent, side="sell"),
        cancel=False,
        quantity=90,
        price=11111,
    )
    with pytest.raises(PreSendFreshnessError):
        await order_execution._execute_kr_order(
            "005930",
            "sell",
            "limit",
            90,
            11111,
            is_mock=False,
            pre_send_hook=gate,
        )
    assert parent.posts == 0
    assert gate.refusal == "lower_guard_refused"
    await gate.close()


@pytest.mark.asyncio
async def test_forwarder_never_sends_a_tick_adjusted_price(setup, monkeypatch):
    from app.mcp_server.tooling import order_execution
    from app.services.brokers.kis import domestic_orders
    from tests.services.execution_intent_gateway.test_kis_live_transport_context import (
        Parent,
    )

    posts = []

    class WireParent(Parent):
        async def _request_with_rate_limit(self, *args, **kwargs):
            await kwargs["pre_send_hook"]()
            posts.append(kwargs["json_body"])
            return {"rt_cd": "0", "output": {"ODNO": "123"}}

    domestic = domestic_orders.DomesticOrderClient(WireParent())
    monkeypatch.setattr(live, "_wire_terms", _REAL_WIRE_TERMS, raising=False)
    monkeypatch.setattr(
        live, "_wire_cancel_identity", _REAL_WIRE_CANCEL_IDENTITY, raising=False
    )
    monkeypatch.setattr(
        domestic_orders, "is_nxt_eligible", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(
        order_execution, "get_kr_security_type", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(order_execution, "_create_kis_client", lambda **_: domestic)
    monkeypatch.setattr(
        order_execution, "start_kis_live_shadow_witness", lambda **_: None
    )

    async def place(**kwargs):
        if kwargs["dry_run"]:
            return {"success": True, "approval_hash": "approved"}
        await order_execution._execute_kr_order(
            kwargs["symbol"],
            kwargs["side"],
            kwargs["order_type"],
            kwargs["quantity"],
            kwargs["price"],
            pre_send_hook=kwargs["pre_send_hook"],
            send_outcome=kwargs["send_outcome"],
        )
        return {"success": True, "broker_status": "accepted", "order_id": "123"}

    monkeypatch.setattr(order_execution, "_place_order_impl", place)
    request = setup.request.model_copy(
        update={"quantity": 90, "limit_price_krw": 11111}
    )
    result = await setup.owner.submit(replace(setup.intent, side="sell"), request)
    assert posts == []
    assert result.not_sent_reason == "lower_guard_refused"


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["submit", "cancel"])
@pytest.mark.parametrize(
    "status,payload,expected",
    [
        (
            200,
            {"rt_cd": "0", "output": {"ODNO": "123", "ORD_TMD": "090000"}},
            "accepted",
        ),
        (200, {"rt_cd": "1", "msg_cd": "REJECT", "output": {}}, "broker_rejected"),
        (200, {"rt_cd": "1", "msg_cd": "EGW00123", "output": {}}, "broker_rejected"),
        (
            200,
            {"rt_cd": "1", "msg_cd": "REJECT", "output": {"ODNO": "123"}},
            "uncertain",
        ),
        (200, {"rt_cd": "1", "msg_cd": "REJECT", "order_id": "123"}, "uncertain"),
        (200, {"msg_cd": "REJECT"}, "uncertain"),
        (400, {"rt_cd": "1", "msg_cd": "REJECT", "output": {}}, "uncertain"),
        (500, {"rt_cd": "1", "msg_cd": "REJECT", "output": {}}, "uncertain"),
        (429, {}, "uncertain"),
        (None, {}, "uncertain"),
    ],
)
async def test_forwarder_classifies_real_domestic_transport_response(
    setup, monkeypatch, action, status, payload, expected
):
    """Exercise the real domestic HTTP boundary without a network connection."""

    import httpx

    from app.core.config import settings
    from app.mcp_server.tooling import order_execution, orders_modify_cancel
    from app.services import kis_live_p2_dispatch
    from app.services.brokers import kis
    from app.services.brokers.kis import domestic_orders
    from app.services.execution_intent_gateway.decisions import ChildState
    from tests.test_kis_base_rate_limit import _FastRetryClient, _FastRetrySettings

    class WireSettings(_FastRetrySettings):
        kis_account_no = "12345678-90"

    class WireParent(_FastRetryClient):
        _hdr_base = {}
        _token_manager = SimpleNamespace(clear_token=AsyncMock())

        @property
        def _settings(self):
            return WireSettings()

        async def _ensure_token(self):
            pass

        def _kis_url(self, path):
            return "https://kis.invalid" + path

    parent = WireParent()
    limiter = SimpleNamespace(acquire=AsyncMock())
    monkeypatch.setattr(parent, "_get_limiter", AsyncMock(return_value=limiter))
    monkeypatch.setattr(parent, "_ensure_client", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        parent,
        "_request_with_rate_limit_with_headers",
        parent._dispatch_rate_limited_with_headers,
    )
    response = httpx.Response(
        status or 200,
        json=payload,
        request=httpx.Request("POST", "https://kis.invalid/order"),
    )
    send = AsyncMock(
        side_effect=httpx.ReadTimeout("lost") if status is None else None,
        return_value=response,
    )
    monkeypatch.setattr(parent, "_execute_http_request", send)
    domestic = domestic_orders.DomesticOrderClient(parent)
    monkeypatch.setattr(
        domestic_orders, "is_nxt_eligible", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(domestic_orders, "account_reference", lambda *_: setup.account)
    monkeypatch.setattr(
        kis_live_p2_dispatch, "account_reference", lambda *_: setup.account
    )
    monkeypatch.setattr(live, "_wire_account_ref", _REAL_WIRE_ACCOUNT_REF)
    monkeypatch.setattr(live, "_wire_terms", _REAL_WIRE_TERMS, raising=False)
    monkeypatch.setattr(
        live, "_wire_cancel_identity", _REAL_WIRE_CANCEL_IDENTITY, raising=False
    )
    monkeypatch.setattr(settings, "order_approval_hash_mode", "required")
    monkeypatch.setenv(kis_live_p2_dispatch.GATE, "true")
    setup.env[kis_live_p2_dispatch.GATE] = "true"
    monkeypatch.setattr(
        order_execution, "get_kr_security_type", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        order_execution, "start_kis_live_shadow_witness", lambda **_: None
    )
    monkeypatch.setattr(order_execution, "_create_kis_client", lambda **_: domestic)

    async def place(**kwargs):
        if kwargs["dry_run"]:
            return {"success": True, "approval_hash": "approved"}
        result = await order_execution._execute_kr_order(
            kwargs["symbol"],
            kwargs["side"],
            kwargs["order_type"],
            kwargs["quantity"],
            kwargs["price"],
            pre_send_hook=kwargs.get("pre_send_hook"),
            send_outcome=kwargs["send_outcome"],
        )
        return {
            "success": True,
            "broker_status": "accepted",
            "order_id": result.get("odno"),
        }

    monkeypatch.setattr(order_execution, "_place_order_impl", place)
    if action == "submit":
        result = await setup.owner.submit(setup.intent, setup.request)
    else:
        target = SimpleNamespace(
            idempotency_key="submit-key-1",
            action="submit",
            state=ChildState.ACCEPTED,
            broker_order_id="123",
            quantity=setup.request.quantity,
            limit_price_krw=70000,
            result={"krx_fwdg_ord_orgno": "10"},
            created_at=NOW,
        )
        setup.owner.journal = SimpleNamespace(
            read_intent_journal=AsyncMock(
                return_value=SimpleNamespace(children=[target])
            )
        )
        monkeypatch.setattr(
            live, "_regular_order_is_open", AsyncMock(return_value="10")
        )
        order_row = {
            "odno": "123",
            "ord_unpr": "70000",
            "rmn_qty": str(target.quantity),
            "sll_buy_dvsn_cd": "02",
            "ord_gno_brno": "10",
        }
        facade = SimpleNamespace(
            inquire_korea_orders=AsyncMock(return_value=[order_row]),
            cancel_korea_order=domestic.cancel_korea_order,
        )
        monkeypatch.setattr(
            orders_modify_cancel, "_create_kis_client", lambda **_: facade
        )
        monkeypatch.setattr(kis, "KISClient", lambda: facade)

        async def cancel(**kwargs):
            return await orders_modify_cancel._cancel_kis_domestic(
                kwargs["order_id"],
                kwargs["symbol"],
                pre_send_hook=kwargs["pre_send_hook"],
            )

        monkeypatch.setattr(orders_modify_cancel, "cancel_order_impl", cancel)
        request = CancelChild(
            action="cancel",
            intent_id=setup.intent.intent_id,
            idempotency_key="cancel-key-1",
            target_idempotency_key="submit-key-1",
        )
        result = await setup.owner.cancel(setup.intent, request, broker_order_id="123")

    assert result.accepted is (expected == "accepted")
    assert result.not_sent_reason == (
        "broker_rejected" if expected == "broker_rejected" else None
    )
    send.assert_awaited_once()
    assert send.await_args.kwargs["json_body"]["EXCG_ID_DVSN_CD"] == "SOR"


@pytest.mark.asyncio
@pytest.mark.parametrize("status,reason", [(200, "broker_rejected"), (500, None)])
async def test_real_place_order_keeps_reservation_after_token_response(
    setup, monkeypatch, status, reason
):
    """The real place-order stack never re-POSTs or releases its live claim."""
    from contextlib import asynccontextmanager

    import httpx

    from app.core.config import settings
    from app.mcp_server.tooling import order_execution
    from app.services import decision_evidence, kis_live_p2_dispatch
    from app.services.brokers.kis import domestic_orders
    from tests.test_kis_base_rate_limit import _FastRetryClient, _FastRetrySettings

    class WireSettings(_FastRetrySettings):
        kis_account_no = "12345678-90"

    class WireParent(_FastRetryClient):
        _hdr_base = {}
        _token_manager = SimpleNamespace(clear_token=AsyncMock())

        @property
        def _settings(self):
            return WireSettings()

        async def _ensure_token(self):
            pass

        def _kis_url(self, path):
            return "https://kis.invalid" + path

    parent = WireParent()
    monkeypatch.setattr(
        parent,
        "_get_limiter",
        AsyncMock(return_value=SimpleNamespace(acquire=AsyncMock())),
    )
    monkeypatch.setattr(parent, "_ensure_client", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        parent,
        "_request_with_rate_limit_with_headers",
        parent._dispatch_rate_limited_with_headers,
    )
    response = httpx.Response(
        status,
        json={"rt_cd": "1", "msg_cd": "EGW00123", "output": {}},
        request=httpx.Request("POST", "https://kis.invalid/order"),
    )
    send = AsyncMock(return_value=response)
    monkeypatch.setattr(parent, "_execute_http_request", send)
    domestic = domestic_orders.DomesticOrderClient(parent)
    monkeypatch.setattr(
        domestic_orders, "is_nxt_eligible", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(domestic_orders, "account_reference", lambda *_: setup.account)
    monkeypatch.setattr(
        kis_live_p2_dispatch, "account_reference", lambda *_: setup.account
    )
    monkeypatch.setattr(live, "_wire_account_ref", _REAL_WIRE_ACCOUNT_REF)
    monkeypatch.setattr(live, "_wire_terms", _REAL_WIRE_TERMS, raising=False)
    monkeypatch.setattr(settings, "order_approval_hash_mode", "required")
    monkeypatch.setenv(kis_live_p2_dispatch.GATE, "true")
    setup.env[kis_live_p2_dispatch.GATE] = "true"
    monkeypatch.setattr(order_execution, "_create_kis_client", lambda **_: domestic)
    monkeypatch.setattr(
        order_execution, "get_kr_security_type", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        order_execution, "start_kis_live_shadow_witness", lambda **_: None
    )
    monkeypatch.setattr(
        order_execution, "_fetch_current_price", AsyncMock(return_value=70000)
    )
    monkeypatch.setattr(
        order_execution,
        "_build_preview",
        AsyncMock(
            return_value={
                "estimated_value": 700000,
                "quantity": 10,
                "price": 70000,
            }
        ),
    )
    monkeypatch.setattr(
        order_execution, "_check_balance_and_warn", AsyncMock(return_value=(None, None))
    )
    monkeypatch.setattr(
        order_execution,
        "evaluate_sector_concentration",
        AsyncMock(return_value={"verdict": "ok"}),
    )
    monkeypatch.setattr(
        order_execution.order_approval,
        "encode_approval_token",
        lambda *_, **__: "approved",
    )
    monkeypatch.setattr(
        order_execution.order_approval,
        "verify_approval_token",
        lambda *_, **__: SimpleNamespace(ok=True),
    )
    monkeypatch.setattr(order_execution, "_record_order_history", AsyncMock())
    monkeypatch.setattr(
        decision_evidence,
        "begin_order_attempt",
        AsyncMock(side_effect=RuntimeError("no observation")),
    )
    reservations = set()

    @asynccontextmanager
    async def fake_session():
        yield object()

    class Intents:
        def __init__(self, _db):
            pass

        async def reserve(self, *, account_scope, idempotency_key, **_):
            reservations.add((account_scope, idempotency_key))
            return 1

        async def release(self, *, account_scope, idempotency_key):
            reservations.remove((account_scope, idempotency_key))
            return 1

    monkeypatch.setattr(order_execution, "_order_session_factory", lambda: fake_session)
    monkeypatch.setattr(order_execution, "OrderSendIntentService", Intents)
    result = await setup.owner.submit(setup.intent, setup.request)
    assert result.not_sent_reason == reason and not result.accepted
    assert reservations == {("kis_live", setup.request.idempotency_key)}
    send.assert_awaited_once()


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
        _accepted_wire()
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
        _accepted_wire()
        return {"success": True, "broker_status": "accepted", "order_id": "123"}

    monkeypatch.setattr(order_execution, "_place_order_impl", order)
    result = await setup.owner.submit(setup.intent, setup.request)
    assert result.accepted and result.broker_order_id == "123"
    assert broken.invalidated and setup.registry.open == 0


@pytest.mark.asyncio
async def test_cancelled_cleanup_still_exits_the_locked_session(setup):
    entered = asyncio.Event()
    exited = asyncio.Event()

    class InterruptedSession(Session):
        async def rollback(self):
            entered.set()
            await asyncio.Event().wait()

        async def __aexit__(self, *args):
            exited.set()
            await super().__aexit__(*args)

    session = InterruptedSession(setup.registry)
    await session.__aenter__()
    gate = live._EdgeGate(setup.owner, setup.intent, cancel=False)
    gate._session_cm = gate._session = session
    cleanup = asyncio.create_task(gate.close())
    await asyncio.wait_for(entered.wait(), timeout=2)
    cleanup.cancel()
    with pytest.raises(asyncio.CancelledError):
        await cleanup
    assert exited.is_set()
    assert setup.registry.open == 0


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
        _accepted_wire()
        return {"success": True, "broker_status": "accepted", "order_id": "123"}

    monkeypatch.setattr(order_execution, "_place_order_impl", order)
    result = await setup.owner.submit(setup.intent, setup.request)
    assert result.accepted and result.broker_order_id == "123"
    assert result.result["requested_venue"] == "SOR"
    assert setup.registry.reads == 2
    assert setup.registry.open == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("replacement_still_holds", [False, True])
async def test_registry_lock_loss_before_send_refuses_even_after_reconnect(
    setup, monkeypatch, replacement_still_holds
):
    from app.mcp_server.tooling import order_execution

    posted = []
    read_kill = setup.kill.read

    async def read_kill_after_lock_loss():
        state = await read_kill()
        if setup.kill.reads == 2:
            setup.registry.backend_pid = 202
            setup.registry.lock_held = replacement_still_holds
            setup.registry.stage = "paused"
        return state

    async def order(**kwargs):
        if kwargs["dry_run"]:
            return {"success": True, "approval_hash": "approved"}
        await kwargs["pre_send_hook"]()
        posted.append(True)
        _accepted_wire()
        return {"success": True, "broker_status": "accepted", "order_id": "123"}

    monkeypatch.setattr(setup.kill, "read", read_kill_after_lock_loss)
    monkeypatch.setattr(order_execution, "_place_order_impl", order)
    result = await setup.owner.submit(setup.intent, setup.request)
    assert posted == []
    assert result.not_sent_reason == "strategy_unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change,reason",
    [("expiry", "authorization_expired"), ("session", "session_closed")],
)
async def test_clock_rechecked_after_final_database_wait(
    setup, monkeypatch, change, reason
):
    from app.mcp_server.tooling import order_execution
    from app.services.execution_intent_gateway.live_authority import SqlStrategyReader

    posted = []
    prove = SqlStrategyReader.send_lock_still_owned

    async def delayed_proof(reader, *args, **kwargs):
        owned = await prove(reader, *args, **kwargs)
        if change == "expiry":
            setup.owner.clock = lambda: setup.intent.expires_at
        else:
            monkeypatch.setattr(setup.owner, "_clock_in_session", lambda _: False)
        return owned

    async def order(**kwargs):
        if kwargs["dry_run"]:
            return {"success": True, "approval_hash": "approved"}
        await kwargs["pre_send_hook"]()
        posted.append(True)
        _accepted_wire()
        return {"success": True, "broker_status": "accepted", "order_id": "123"}

    monkeypatch.setattr(SqlStrategyReader, "send_lock_still_owned", delayed_proof)
    monkeypatch.setattr(order_execution, "_place_order_impl", order)
    result = await setup.owner.submit(setup.intent, setup.request)
    assert result.not_sent_reason == reason
    assert posted == []


@pytest.mark.asyncio
async def test_freeze_waits_for_inflight_send_authority(setup, monkeypatch):
    from app.mcp_server.tooling import order_execution
    from app.services.execution_intent_gateway.live_authority import SqlStrategyReader

    posted_modes = []
    prove = SqlStrategyReader.send_lock_still_owned
    freeze_task = None

    async def delayed_proof(reader, *args, **kwargs):
        nonlocal freeze_task
        freeze_task = asyncio.create_task(setup.kill.freeze())
        await asyncio.sleep(0)
        return await prove(reader, *args, **kwargs)

    async def order(**kwargs):
        if kwargs["dry_run"]:
            return {"success": True, "approval_hash": "approved"}
        await kwargs["pre_send_hook"]()
        posted_modes.append(setup.kill.mode)
        _accepted_wire()
        return {"success": True, "broker_status": "accepted", "order_id": "123"}

    monkeypatch.setattr(SqlStrategyReader, "send_lock_still_owned", delayed_proof)
    monkeypatch.setattr(order_execution, "_place_order_impl", order)
    result = await setup.owner.submit(setup.intent, setup.request)
    assert freeze_task is not None
    await freeze_task
    assert result.accepted
    assert posted_modes == [KillMode.ACTIVE]
    assert setup.kill.mode is KillMode.GLOBAL_FREEZE


@pytest.mark.asyncio
async def test_freeze_committed_before_account_lock_refuses_send(setup, monkeypatch):
    from app.mcp_server.tooling import order_execution

    posted = []
    waiting = asyncio.Event()
    read_for_send = setup.kill.read_for_send
    await setup.kill.row_lock.acquire()

    async def blocked_read(*args, **kwargs):
        waiting.set()
        return await read_for_send(*args, **kwargs)

    async def order(**kwargs):
        if kwargs["dry_run"]:
            return {"success": True, "approval_hash": "approved"}
        await kwargs["pre_send_hook"]()
        posted.append(True)
        return {}

    monkeypatch.setattr(setup.kill, "read_for_send", blocked_read)
    monkeypatch.setattr(order_execution, "_place_order_impl", order)
    submission = asyncio.create_task(setup.owner.submit(setup.intent, setup.request))
    try:
        await asyncio.wait_for(waiting.wait(), timeout=2)
        setup.kill.mode = KillMode.GLOBAL_FREEZE
    finally:
        setup.kill.row_lock.release()
    result = await submission
    assert result.not_sent_reason == "submissions_killed"
    assert posted == []


@pytest.mark.asyncio
async def test_transport_releases_authority_before_post_response_work(
    setup, monkeypatch
):
    import httpx

    from app.mcp_server.tooling import order_execution
    from app.services.brokers.kis import domestic_orders
    from tests.test_kis_base_rate_limit import _FastRetryClient, _FastRetrySettings

    class WireSettings(_FastRetrySettings):
        kis_account_no = "12345678-90"

    class WireParent(_FastRetryClient):
        _hdr_base = {}

        @property
        def _settings(self):
            return WireSettings()

        async def _ensure_token(self):
            pass

        def _kis_url(self, path):
            return "https://kis.invalid" + path

    parent = WireParent()
    monkeypatch.setattr(
        parent,
        "_get_limiter",
        AsyncMock(return_value=SimpleNamespace(acquire=AsyncMock())),
    )
    monkeypatch.setattr(parent, "_ensure_client", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        parent,
        "_request_with_rate_limit_with_headers",
        parent._dispatch_rate_limited_with_headers,
    )

    async def response(*args, **kwargs):
        assert setup.kill.row_lock.locked()
        assert setup.registry.plan_lock.locked()
        return httpx.Response(
            200,
            json={"rt_cd": "0", "output": {"ODNO": "123"}},
            request=httpx.Request("POST", "https://kis.invalid/order"),
        )

    monkeypatch.setattr(parent, "_execute_http_request", response)
    domestic = domestic_orders.DomesticOrderClient(parent)
    monkeypatch.setattr(
        domestic_orders, "is_nxt_eligible", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(
        order_execution, "get_kr_security_type", AsyncMock(return_value=None)
    )
    monkeypatch.setattr(order_execution, "_create_kis_client", lambda **_: domestic)
    monkeypatch.setattr(
        order_execution, "start_kis_live_shadow_witness", lambda **_: None
    )
    post_response = []
    tasks = []

    async def publish():
        async with setup.registry.plan_lock:
            setup.registry.plan_version = 2

    async def place(**kwargs):
        if kwargs["dry_run"]:
            return {"success": True, "approval_hash": "approved"}
        wire = await order_execution._execute_kr_order(
            kwargs["symbol"],
            kwargs["side"],
            kwargs["order_type"],
            kwargs["quantity"],
            kwargs["price"],
            pre_send_hook=kwargs["pre_send_hook"],
            send_outcome=kwargs["send_outcome"],
        )
        tasks.extend(
            [asyncio.create_task(setup.kill.freeze()), asyncio.create_task(publish())]
        )
        await asyncio.sleep(0)
        post_response.append(tuple(task.done() for task in tasks))
        return {"success": True, "broker_status": "accepted", "order_id": wire["odno"]}

    monkeypatch.setattr(order_execution, "_place_order_impl", place)
    result = await setup.owner.submit(setup.intent, setup.request)
    await asyncio.gather(*tasks)
    assert result.accepted
    assert post_response == [(True, True)]


@pytest.mark.asyncio
@pytest.mark.parametrize("ledger_id", [123, None])
async def test_cancel_during_ack_cleanup_preserves_order_evidence(
    setup, monkeypatch, ledger_id
):
    import httpx

    from app.services.execution_intent_gateway.decisions import ChildState

    entered = asyncio.Event()
    release = asyncio.Event()
    posts = []

    class DelayedRollback(Session):
        async def rollback(self):
            entered.set()
            await release.wait()
            await super().rollback()

    sessions = [Session(setup.registry), DelayedRollback(setup.registry)]
    setup.owner.session_factory = lambda: sessions.pop(0)

    async def reply(request):
        posts.append(request.url.path)
        return httpx.Response(200, json={"rt_cd": "0", "output": {"ODNO": "123"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        gateway, store, ledger = _gateway_with_real_kis_transport(
            setup, monkeypatch, client, ledger_id=ledger_id
        )
        request = asyncio.create_task(gateway.handle(setup.request, confirm=True))
        await asyncio.wait_for(entered.wait(), timeout=2)
        request.cancel()
        await asyncio.sleep(0)
        request.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(request, timeout=2)
        child = store.child(setup.request.idempotency_key)
        assert ledger.await_count == 1
        assert (child.state, child.broker_order_id) == (ChildState.ACCEPTED, "123")
        replay = await gateway.handle(setup.request, confirm=True)
        assert (replay.status, replay.broker_order_id, replay.replayed) == (
            "accepted",
            "123",
            True,
        )
        assert len(posts) == 1


@pytest.mark.asyncio
async def test_repeated_cancellation_during_journal_commit_preserves_ack(
    setup, monkeypatch
):
    import httpx

    from app.services.execution_intent_gateway.decisions import ChildState

    entered = asyncio.Event()
    release = asyncio.Event()
    posts = []

    async def reply(request):
        posts.append(request.url.path)
        return httpx.Response(200, json={"rt_cd": "0", "output": {"ODNO": "123"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        gateway, store, ledger = _gateway_with_real_kis_transport(
            setup, monkeypatch, client
        )
        finish = store.finish

        async def blocked_finish(*args, **kwargs):
            entered.set()
            await release.wait()
            return await finish(*args, **kwargs)

        monkeypatch.setattr(store, "finish", blocked_finish)
        request = asyncio.create_task(gateway.handle(setup.request, confirm=True))
        await asyncio.wait_for(entered.wait(), timeout=2)
        request.cancel()
        await asyncio.sleep(0)
        request.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(request, timeout=2)
        child = store.child(setup.request.idempotency_key)
        assert (child.state, child.broker_order_id) == (ChildState.ACCEPTED, "123")
        assert ledger.await_count == 1 and len(posts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field,order_id,padding",
    [("ODNO", "123", ""), ("ORD_NO", "000123", "x" * 17000)],
)
async def test_cancelled_send_task_recovers_ack_to_journal_before_cancel(
    setup, monkeypatch, field, order_id, padding
):
    import httpx

    from app.services.execution_intent_gateway.decisions import ChildState

    cleanup_entered = asyncio.Event()
    finish_entered = asyncio.Event()
    finish_release = asyncio.Event()
    posts = []
    worker = None

    class CancelledRollback(Session):
        async def rollback(self):
            nonlocal worker
            worker = asyncio.current_task()
            cleanup_entered.set()
            await asyncio.Event().wait()

        async def __aexit__(self, *args):
            await super().rollback()
            await super().__aexit__(*args)

    sessions = [Session(setup.registry), CancelledRollback(setup.registry)]
    setup.owner.session_factory = lambda: sessions.pop(0)

    async def reply(request):
        posts.append(request.url.path)
        return httpx.Response(
            200, json={"rt_cd": "0", "output": {field: order_id}, "padding": padding}
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        gateway, store, ledger = _gateway_with_real_kis_transport(
            setup, monkeypatch, client
        )
        finish = store.finish

        async def blocked_finish(*args, **kwargs):
            finish_entered.set()
            await finish_release.wait()
            return await finish(*args, **kwargs)

        monkeypatch.setattr(store, "finish", blocked_finish)
        request = asyncio.create_task(gateway.handle(setup.request, confirm=True))
        await asyncio.wait_for(cleanup_entered.wait(), timeout=2)
        assert worker is not None
        worker.cancel()
        await asyncio.wait_for(finish_entered.wait(), timeout=2)
        request.cancel()
        await asyncio.sleep(0)
        finish_release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(request, timeout=2)
        child = store.child(setup.request.idempotency_key)
        assert (child.state, child.broker_order_id) == (ChildState.ACCEPTED, order_id)
        replay = await gateway.handle(setup.request, confirm=True)
        assert (replay.status, replay.broker_order_id, replay.replayed) == (
            "accepted",
            order_id,
            True,
        )
        assert len(posts) == 1 and ledger.await_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,payload",
    [
        (500, {"rt_cd": "0", "output": {"ODNO": "123"}}),
        (200, {"rt_cd": "0", "output": {}}),
        (200, {"rt_cd": "1", "output": {"ODNO": "123"}}),
        (200, {"rt_cd": "0", "output": {"ODNO": "123", "ORD_NO": "456"}}),
    ],
)
async def test_cancelled_send_does_not_treat_ambiguous_reply_as_ack(
    setup, monkeypatch, status, payload
):
    import httpx

    from app.services.execution_intent_gateway.decisions import ChildState

    entered = asyncio.Event()
    posts = []
    worker = None

    class CancelledRollback(Session):
        async def rollback(self):
            nonlocal worker
            worker = asyncio.current_task()
            entered.set()
            await asyncio.Event().wait()

        async def __aexit__(self, *args):
            await super().rollback()
            await super().__aexit__(*args)

    sessions = [Session(setup.registry), CancelledRollback(setup.registry)]
    setup.owner.session_factory = lambda: sessions.pop(0)

    async def reply(request):
        posts.append(request.url.path)
        return httpx.Response(status, json=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        gateway, store, ledger = _gateway_with_real_kis_transport(
            setup, monkeypatch, client
        )
        request = asyncio.create_task(gateway.handle(setup.request, confirm=True))
        await asyncio.wait_for(entered.wait(), timeout=2)
        assert worker is not None
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(request, timeout=2)
        child = store.child(setup.request.idempotency_key)
        assert (child.state, child.broker_order_id) == (ChildState.SENDING, None)
        replay = await gateway.handle(setup.request, confirm=True)
        assert (replay.status, replay.replayed) == ("sending", True)
        assert len(posts) == 1 and ledger.await_count == 0


@pytest.mark.asyncio
async def test_cancelled_ack_retries_journal_after_releasing_plan_guard(
    setup, monkeypatch
):
    from contextlib import asynccontextmanager

    import httpx

    from app.services.execution_intent_gateway.decisions import ChildState

    cleanup_entered = asyncio.Event()
    cleanup_release = asyncio.Event()
    guard_released = asyncio.Event()
    retry_entered = asyncio.Event()
    retry_release = asyncio.Event()
    writes = []
    posts = []

    class DelayedRollback(Session):
        async def rollback(self):
            cleanup_entered.set()
            await cleanup_release.wait()
            await super().rollback()

    class Guard:
        @asynccontextmanager
        async def pre_send(self, intent, action):
            try:
                yield None
            finally:
                guard_released.set()

    sessions = [Session(setup.registry), DelayedRollback(setup.registry)]
    setup.owner.session_factory = lambda: sessions.pop(0)

    async def reply(request):
        posts.append(request.url.path)
        return httpx.Response(200, json={"rt_cd": "0", "output": {"ODNO": "123"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        gateway, store, ledger = _gateway_with_real_kis_transport(
            setup, monkeypatch, client, ledger_id=None
        )
        gateway._plan_guard = Guard()
        finish = store.finish

        async def flaky_finish(*args, **kwargs):
            writes.append(True)
            if len(writes) <= 2:
                raise ConnectionError("journal unavailable")
            assert guard_released.is_set()
            retry_entered.set()
            await retry_release.wait()
            return await finish(*args, **kwargs)

        monkeypatch.setattr(store, "finish", flaky_finish)
        request = asyncio.create_task(gateway.handle(setup.request, confirm=True))
        await asyncio.wait_for(cleanup_entered.wait(), timeout=2)
        request.cancel()
        cleanup_release.set()
        await asyncio.wait_for(retry_entered.wait(), timeout=2)
        assert not request.done() and guard_released.is_set()
        request.cancel()
        await asyncio.sleep(0)
        retry_release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(request, timeout=2)
        child = store.child(setup.request.idempotency_key)
        assert (child.state, child.broker_order_id) == (ChildState.ACCEPTED, "123")
        assert ledger.await_count == 1 and len(posts) == 1


@pytest.mark.asyncio
async def test_stalled_plan_guard_cleanup_does_not_block_ack_recovery(
    setup, monkeypatch
):
    from contextlib import asynccontextmanager

    import httpx

    from app.services.execution_intent_gateway import gateway as gateway_module
    from app.services.execution_intent_gateway.decisions import ChildState

    monkeypatch.setattr(gateway_module, "_LIVE_PLAN_GUARD_CLOSE_TIMEOUT_SECONDS", 0.05)
    edge_cleanup_entered = asyncio.Event()
    guard_cleanup_cancelled = asyncio.Event()
    worker = None
    posts = []

    class CancelledRollback(Session):
        async def rollback(self):
            nonlocal worker
            worker = asyncio.current_task()
            edge_cleanup_entered.set()
            await asyncio.Event().wait()

        async def __aexit__(self, *args):
            await super().rollback()
            await super().__aexit__(*args)

    class StalledGuard:
        @asynccontextmanager
        async def pre_send(self, intent, action):
            try:
                yield None
            finally:
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    guard_cleanup_cancelled.set()
                    raise

    sessions = [Session(setup.registry), CancelledRollback(setup.registry)]
    setup.owner.session_factory = lambda: sessions.pop(0)

    async def reply(request):
        posts.append(request.url.path)
        return httpx.Response(200, json={"rt_cd": "0", "output": {"ODNO": "123"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        gateway, store, ledger = _gateway_with_real_kis_transport(
            setup, monkeypatch, client
        )
        gateway._plan_guard = StalledGuard()
        submission = asyncio.create_task(gateway.handle(setup.request, confirm=True))
        await asyncio.wait_for(edge_cleanup_entered.wait(), timeout=2)
        assert worker is not None
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(submission, timeout=1)
        await asyncio.wait_for(guard_cleanup_cancelled.wait(), timeout=1)
        child = store.child(setup.request.idempotency_key)
        assert (child.state, child.broker_order_id) == (ChildState.ACCEPTED, "123")
        assert len(posts) == 1 and ledger.await_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    ["lost_reply", "stalled_write", "slow_write_and_read", "slow_false_and_read"],
)
async def test_cancelled_ack_recovers_after_journal_write_failure(
    setup, monkeypatch, failure
):
    import httpx

    from app.services.execution_intent_gateway import gateway as gateway_module
    from app.services.execution_intent_gateway.decisions import ChildState

    monkeypatch.setattr(gateway_module, "_LIVE_ACK_JOURNAL_TIMEOUT_SECONDS", 0.05)
    entered = asyncio.Event()
    posts = []
    worker = None

    class CancelledRollback(Session):
        async def rollback(self):
            nonlocal worker
            worker = asyncio.current_task()
            entered.set()
            await asyncio.Event().wait()

        async def __aexit__(self, *args):
            await super().rollback()
            await super().__aexit__(*args)

    sessions = [Session(setup.registry), CancelledRollback(setup.registry)]
    setup.owner.session_factory = lambda: sessions.pop(0)

    async def reply(request):
        posts.append(request.url.path)
        return httpx.Response(200, json={"rt_cd": "0", "output": {"ODNO": "123"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        gateway, store, ledger = _gateway_with_real_kis_transport(
            setup, monkeypatch, client
        )
        finish = store.finish
        read_child = store.read_child
        calls = []

        async def lost_reply(*args, **kwargs):
            calls.append(True)
            if len(calls) == 1 and failure == "stalled_write":
                await asyncio.Event().wait()
            if failure in {"slow_write_and_read", "slow_false_and_read"}:
                await asyncio.sleep(0.03)
            recorded = await finish(*args, **kwargs)
            if failure in {"lost_reply", "slow_write_and_read"} or (
                failure == "slow_false_and_read" and len(calls) == 1
            ):
                raise ConnectionError("commit response lost")
            return recorded

        async def delayed_read(*args, **kwargs):
            if failure == "slow_false_and_read" and len(calls) == 1:
                return None
            if failure in {"slow_write_and_read", "slow_false_and_read"} and calls:
                await asyncio.sleep(0.03)
            return await read_child(*args, **kwargs)

        monkeypatch.setattr(store, "finish", lost_reply)
        monkeypatch.setattr(store, "read_child", delayed_read)
        request = asyncio.create_task(gateway.handle(setup.request, confirm=True))
        await asyncio.wait_for(entered.wait(), timeout=2)
        assert worker is not None
        worker.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(request, timeout=2)
        child = store.child(setup.request.idempotency_key)
        assert (child.state, child.broker_order_id) == (ChildState.ACCEPTED, "123")
        assert len(calls) == (
            2 if failure in {"stalled_write", "slow_false_and_read"} else 1
        )
        assert len(posts) == 1 and ledger.await_count == 0


@pytest.mark.asyncio
async def test_trickling_http_response_deadline_releases_freeze_and_is_uncertain(
    setup, monkeypatch
):
    import httpx

    from app.services.execution_intent_gateway.decisions import ChildState

    monkeypatch.setattr(
        live, "LIVE_SEND_AUTHORITY_TIMEOUT_SECONDS", 0.05, raising=False
    )
    started = asyncio.Event()
    closed = asyncio.Event()
    chunks = []
    posts = []

    class DripStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            try:
                for _ in range(100):
                    chunks.append(b" ")
                    started.set()
                    yield b" "
                    await asyncio.sleep(0.005)
            finally:
                closed.set()

        async def aclose(self):
            closed.set()

    async def reply(request):
        posts.append(request.url.path)
        return httpx.Response(200, stream=DripStream())

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        gateway, store, ledger = _gateway_with_real_kis_transport(
            setup, monkeypatch, client
        )
        submission = asyncio.create_task(gateway.handle(setup.request, confirm=True))
        await asyncio.wait_for(started.wait(), timeout=2)
        freeze = asyncio.create_task(setup.kill.freeze())
        await asyncio.sleep(0)
        assert not freeze.done()
        done, _ = await asyncio.wait({submission}, timeout=0.25)
        result = await asyncio.wait_for(submission, timeout=2)
        await asyncio.wait_for(freeze, timeout=2)
        assert done, "trickling response exceeded the total send deadline"
        assert result.status == "uncertain"
        assert store.child(setup.request.idempotency_key).state is ChildState.UNCERTAIN
        replay = await gateway.handle(setup.request, confirm=True)
        assert (replay.status, replay.replayed) == ("uncertain", True)
        assert len(posts) == 1 and len(chunks) > 1 and closed.is_set()
        assert ledger.await_count == 0


@pytest.mark.asyncio
async def test_cancel_after_post_waits_for_deadline_and_never_resends(
    setup, monkeypatch
):
    import httpx

    from app.services.execution_intent_gateway.decisions import ChildState

    monkeypatch.setattr(
        live, "LIVE_SEND_AUTHORITY_TIMEOUT_SECONDS", 0.05, raising=False
    )
    started = asyncio.Event()
    posts = []

    async def reply(request):
        posts.append(request.url.path)
        started.set()
        await asyncio.Event().wait()

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        gateway, store, ledger = _gateway_with_real_kis_transport(
            setup, monkeypatch, client
        )
        request = asyncio.create_task(gateway.handle(setup.request, confirm=True))
        await asyncio.wait_for(started.wait(), timeout=2)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(request, timeout=2)
        child = store.child(setup.request.idempotency_key)
        assert child.state is ChildState.UNCERTAIN
        replay = await gateway.handle(setup.request, confirm=True)
        assert (replay.status, replay.replayed) == ("uncertain", True)
        assert len(posts) == 1 and ledger.await_count == 0


@pytest.mark.asyncio
async def test_plan_guard_deadline_expires_during_preview_without_a_send(
    setup, monkeypatch
):
    import httpx

    from app.mcp_server.tooling import order_execution
    from app.services.execution_intent_gateway import plan_binding
    from app.services.execution_intent_gateway.decisions import ChildState

    monkeypatch.setattr(plan_binding, "LIVE_PLAN_GUARD_BUDGET_SECONDS", 0.05)
    posts = []

    async def reply(request):
        posts.append(request.url.path)
        return httpx.Response(200, json={"rt_cd": "0", "output": {"ODNO": "123"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        gateway, store, ledger = _gateway_with_real_kis_transport(
            setup, monkeypatch, client
        )
        place = order_execution._place_order_impl

        async def slow_preview(**kwargs):
            if kwargs["dry_run"]:
                await asyncio.sleep(0.08)
            return await place(**kwargs)

        monkeypatch.setattr(order_execution, "_place_order_impl", slow_preview)
        result = await asyncio.wait_for(
            gateway.handle(setup.request, confirm=True), timeout=2
        )
        assert (result.status, result.reason) == ("refused", "lower_guard_refused")
        assert store.child(setup.request.idempotency_key).state is ChildState.NOT_SENT
        assert posts == [] and ledger.await_count == 0


@pytest.mark.asyncio
async def test_deadline_during_final_lock_proof_refuses_before_http(setup, monkeypatch):
    import httpx

    from app.services.execution_intent_gateway.decisions import ChildState
    from app.services.execution_intent_gateway.live_authority import SqlStrategyReader

    monkeypatch.setattr(
        live, "LIVE_SEND_AUTHORITY_TIMEOUT_SECONDS", 0.05, raising=False
    )
    entered = asyncio.Event()
    posts = []

    async def stalled_proof(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    async def reply(request):
        posts.append(request.url.path)
        return httpx.Response(200, json={})

    monkeypatch.setattr(SqlStrategyReader, "send_lock_still_owned", stalled_proof)
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        gateway, store, ledger = _gateway_with_real_kis_transport(
            setup, monkeypatch, client
        )
        submission = asyncio.create_task(gateway.handle(setup.request, confirm=True))
        await asyncio.wait_for(entered.wait(), timeout=2)
        freeze = asyncio.create_task(setup.kill.freeze())
        await asyncio.sleep(0)
        assert not freeze.done()
        result = await asyncio.wait_for(submission, timeout=2)
        await asyncio.wait_for(freeze, timeout=2)
        assert (result.status, result.reason) == ("refused", "lower_guard_refused")
        assert store.child(setup.request.idempotency_key).state is ChildState.NOT_SENT
        assert posts == [] and ledger.await_count == 0


@pytest.mark.asyncio
async def test_stalled_cleanup_after_ack_is_bounded_and_preserves_order(
    setup, monkeypatch
):
    import httpx

    from app.services.execution_intent_gateway.decisions import ChildState

    monkeypatch.setattr(live, "LIVE_SEND_CLEANUP_TIMEOUT_SECONDS", 0.05, raising=False)
    entered = asyncio.Event()
    release = asyncio.Event()
    invalidated = asyncio.Event()

    class StalledSession(Session):
        async def rollback(self):
            entered.set()
            await release.wait()
            await super().rollback()

        async def invalidate(self):
            invalidated.set()
            await super().rollback()

    sessions = [Session(setup.registry), StalledSession(setup.registry)]
    setup.owner.session_factory = lambda: sessions.pop(0)

    async def reply(request):
        return httpx.Response(200, json={"rt_cd": "0", "output": {"ODNO": "123"}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        gateway, store, ledger = _gateway_with_real_kis_transport(
            setup, monkeypatch, client
        )
        submission = asyncio.create_task(gateway.handle(setup.request, confirm=True))
        await asyncio.wait_for(entered.wait(), timeout=2)
        done, _ = await asyncio.wait({submission}, timeout=0.3)
        release.set()
        result = await asyncio.wait_for(submission, timeout=2)
        assert done, "session cleanup blocked after the HTTP response"
        assert invalidated.is_set()
        assert (result.status, result.broker_order_id) == ("accepted", "123")
        assert ledger.await_count == 1
        assert store.child(setup.request.idempotency_key).state is ChildState.ACCEPTED


@pytest.mark.asyncio
async def test_cancel_before_dispatch_never_sends(setup, monkeypatch):
    import httpx

    from app.mcp_server.tooling import orders_kis_variants
    from app.services.execution_intent_gateway.decisions import ChildState

    entered = asyncio.Event()
    posts = []

    async def waiting_warning(_symbol):
        entered.set()
        await asyncio.Event().wait()

    async def reply(request):
        posts.append(request.url.path)
        return httpx.Response(200, json={})

    monkeypatch.setattr(
        orders_kis_variants, "_check_toss_warnings_for_kis_buy", waiting_warning
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        gateway, store, ledger = _gateway_with_real_kis_transport(
            setup, monkeypatch, client
        )
        request = asyncio.create_task(gateway.handle(setup.request, confirm=True))
        await asyncio.wait_for(entered.wait(), timeout=2)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(request, timeout=2)
        assert store.child(setup.request.idempotency_key).state is ChildState.SENDING
        replay = await gateway.handle(setup.request, confirm=True)
        assert replay.status == "sending" and replay.replayed
        assert posts == [] and ledger.await_count == 0


@pytest.mark.asyncio
async def test_level_plan_superseded_during_preview_is_not_sent(setup, monkeypatch):
    from app.mcp_server.tooling import order_execution

    posted = []

    async def order(**kwargs):
        if kwargs["dry_run"]:
            setup.registry.plan_version = 2
            return {"success": True, "approval_hash": "approved"}
        await kwargs["pre_send_hook"]()
        posted.append(True)
        _accepted_wire()
        return {"success": True, "broker_status": "accepted", "order_id": "123"}

    monkeypatch.setattr(order_execution, "_place_order_impl", order)
    result = await setup.owner.submit(setup.intent, setup.request)
    assert result.not_sent_reason == "plan_version_stale"
    assert posted == []


@pytest.mark.asyncio
async def test_stale_level_plan_is_journaled_as_not_sent_and_replayed(
    setup, monkeypatch
):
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

    posted = []

    async def order(**kwargs):
        if kwargs["dry_run"]:
            setup.registry.plan_version = 2
            return {"success": True, "approval_hash": "approved"}
        await kwargs["pre_send_hook"]()
        posted.append(True)
        _accepted_wire()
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
    replay = await gateway.handle(setup.request, confirm=True)
    assert (first.status, first.reason) == ("refused", "plan_version_stale")
    assert (replay.status, replay.reason, replay.replayed) == (
        "refused",
        "plan_version_stale",
        True,
    )
    assert store.child(setup.request.idempotency_key).state is ChildState.NOT_SENT
    assert posted == []


@pytest.mark.asyncio
async def test_level_plan_publisher_waits_for_inflight_send(setup, monkeypatch):
    from app.mcp_server.tooling import order_execution
    from app.services.execution_intent_gateway.live_authority import SqlStrategyReader

    posted_versions = []
    prove = SqlStrategyReader.send_lock_still_owned
    publish_task = None

    async def publish():
        async with setup.registry.plan_lock:
            setup.registry.plan_version = 2

    async def delayed_proof(reader, *args, **kwargs):
        nonlocal publish_task
        publish_task = asyncio.create_task(publish())
        await asyncio.sleep(0)
        return await prove(reader, *args, **kwargs)

    async def order(**kwargs):
        if kwargs["dry_run"]:
            return {"success": True, "approval_hash": "approved"}
        await kwargs["pre_send_hook"]()
        posted_versions.append(setup.registry.plan_version)
        _accepted_wire()
        return {"success": True, "broker_status": "accepted", "order_id": "123"}

    monkeypatch.setattr(SqlStrategyReader, "send_lock_still_owned", delayed_proof)
    monkeypatch.setattr(order_execution, "_place_order_impl", order)
    result = await setup.owner.submit(setup.intent, setup.request)
    assert publish_task is not None
    await publish_task
    assert result.accepted
    assert posted_versions == [1]
    assert setup.registry.plan_version == 2


@pytest.mark.asyncio
async def test_lost_level_plan_lock_refuses_before_broker_send(setup, monkeypatch):
    from app.mcp_server.tooling import order_execution

    setup.registry.plan_lock_held = False
    posted = []

    async def order(**kwargs):
        if kwargs["dry_run"]:
            return {"success": True, "approval_hash": "approved"}
        await kwargs["pre_send_hook"]()
        posted.append(True)
        return {}

    monkeypatch.setattr(order_execution, "_place_order_impl", order)
    result = await setup.owner.submit(setup.intent, setup.request)
    assert result.not_sent_reason == "strategy_unavailable"
    assert posted == []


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
    monkeypatch.setattr(live, "_regular_order_is_open", AsyncMock(return_value="10"))
    calls = []

    async def cancel(**kwargs):
        await kwargs["pre_send_hook"]()
        _accepted_wire()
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
        current_attempt().dispatched()
        raise TimeoutError()

    monkeypatch.setattr(order_execution, "_place_order_impl", order)
    result = await setup.owner.submit(setup.intent, setup.request)
    assert not result.accepted and result.not_sent_reason is None
    assert setup.registry.open == 0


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
        "ord_gno_brno": "10",
    } | change
    client = SimpleNamespace(inquire_korea_orders=AsyncMock(return_value=[row]))
    monkeypatch.setattr(kis, "KISClient", lambda: client)
    assert (
        await live._regular_order_is_open(setup.intent, "123", 10, 70000) is not None
    ) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changed",
    [
        {"ord_gno_brno": "other-branch"},
        {"sll_buy_dvsn_cd": "01"},
        {"rmn_qty": "11"},
    ],
)
async def test_regular_cancel_checks_the_second_read_at_the_http_edge(
    setup, monkeypatch, changed
):
    from app.mcp_server.tooling import orders_modify_cancel
    from app.services.brokers import kis
    from app.services.brokers.kis import domestic_orders
    from app.services.execution_intent_gateway.decisions import ChildState
    from tests.services.execution_intent_gateway.test_kis_live_transport_context import (
        Parent,
    )

    posts = []

    class WireParent(Parent):
        async def _request_with_rate_limit(self, *args, **kwargs):
            await kwargs["pre_send_hook"]()
            posts.append(kwargs["json_body"])
            return {"rt_cd": "0", "output": {"ODNO": "123"}}

    row = {
        "odno": "123",
        "pdno": "005930",
        "ord_unpr": "70000",
        "ord_qty": "10",
        "rmn_qty": "10",
        "sll_buy_dvsn_cd": "02",
        "ord_gno_brno": "10",
    }
    first = SimpleNamespace(inquire_korea_orders=AsyncMock(return_value=[row]))
    domestic = domestic_orders.DomesticOrderClient(WireParent())
    second = SimpleNamespace(
        inquire_korea_orders=AsyncMock(return_value=[row | changed]),
        cancel_korea_order=domestic.cancel_korea_order,
    )
    monkeypatch.setattr(kis, "KISClient", lambda: first)
    monkeypatch.setattr(orders_modify_cancel, "_create_kis_client", lambda **_: second)
    monkeypatch.setattr(
        domestic_orders, "is_nxt_eligible", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(live, "_wire_terms", _REAL_WIRE_TERMS, raising=False)
    monkeypatch.setattr(
        live, "_wire_cancel_identity", _REAL_WIRE_CANCEL_IDENTITY, raising=False
    )

    async def cancel(**kwargs):
        return await orders_modify_cancel._cancel_kis_domestic(
            kwargs["order_id"], kwargs["symbol"], pre_send_hook=kwargs["pre_send_hook"]
        )

    monkeypatch.setattr(orders_modify_cancel, "cancel_order_impl", cancel)
    target = SimpleNamespace(
        idempotency_key="submit-key-1",
        action="submit",
        state=ChildState.ACCEPTED,
        broker_order_id="123",
        quantity=10,
        limit_price_krw=70000,
        result={"krx_fwdg_ord_orgno": "10"},
        created_at=NOW,
    )
    setup.owner.journal = SimpleNamespace(
        read_intent_journal=AsyncMock(return_value=SimpleNamespace(children=[target]))
    )
    request = CancelChild(
        action="cancel",
        intent_id=setup.intent.intent_id,
        idempotency_key="cancel-key-1",
        target_idempotency_key="submit-key-1",
    )
    result = await setup.owner.cancel(setup.intent, request, broker_order_id="123")
    assert posts == []
    assert result.not_sent_reason == "lower_guard_refused"


@pytest.mark.asyncio
async def test_cancel_rechecks_order_day_at_the_send_edge(setup, monkeypatch):
    from app.mcp_server.tooling import orders_modify_cancel
    from app.services.execution_intent_gateway.decisions import ChildState

    target = SimpleNamespace(
        idempotency_key="submit-key-1",
        action="submit",
        state=ChildState.ACCEPTED,
        broker_order_id="123",
        quantity=10,
        limit_price_krw=70000,
        result={"krx_fwdg_ord_orgno": "10"},
        created_at=NOW,
    )
    setup.owner.journal = SimpleNamespace(
        read_intent_journal=AsyncMock(return_value=SimpleNamespace(children=[target]))
    )
    monkeypatch.setattr(live, "_regular_order_is_open", AsyncMock(return_value="10"))
    sent = []

    async def cancel(**kwargs):
        setup.owner.clock = lambda: NOW + timedelta(days=1)
        await kwargs["pre_send_hook"]()
        sent.append(True)
        _accepted_wire()
        return {"success": True}

    monkeypatch.setattr(orders_modify_cancel, "cancel_order_impl", cancel)
    request = CancelChild(
        action="cancel",
        intent_id=setup.intent.intent_id,
        idempotency_key="cancel-key-1",
        target_idempotency_key="submit-key-1",
    )
    result = await setup.owner.cancel(setup.intent, request, broker_order_id="123")
    assert sent == []
    assert result.not_sent_reason == "lower_guard_refused"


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
