"""The KR live forwarder refuses stale authority before the mutation edge."""

from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.schemas.execution_intent import CancelChild, SubmitChild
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


def _accepted_wire():
    attempt = current_attempt()
    attempt.dispatched()
    attempt.observe(200, {"rt_cd": "0"})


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
@pytest.mark.parametrize("venue", ["KRX", "NXT"])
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
    setup, monkeypatch, venue, action, status, payload, expected
):
    """Exercise the real P2/domestic HTTP boundary without a network connection."""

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
    if venue == "NXT":
        setup.intent = replace(
            setup.intent, venue="nxt", plan_venue="NXT", plan_session="nxt_pre"
        )
        setup.request = setup.request.model_copy(update={"quantity": 14})
        if action == "cancel":
            setup.owner.clock = lambda: NOW - timedelta(hours=1, minutes=40)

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
    assert send.await_args.kwargs["json_body"]["EXCG_ID_DVSN_CD"] == (
        "NXT" if venue == "NXT" else "SOR"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("venue", ["KRX", "NXT"])
@pytest.mark.parametrize("status,reason", [(200, "broker_rejected"), (500, None)])
async def test_real_place_order_keeps_reservation_after_token_response(
    setup, monkeypatch, venue, status, reason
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
    if venue == "NXT":
        setup.intent = replace(
            setup.intent, venue="nxt", plan_venue="NXT", plan_session="nxt_pre"
        )
        setup.request = setup.request.model_copy(update={"quantity": 14})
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
    monkeypatch.setattr(live, "_wire_terms", lambda: (14, 70000))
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
        _accepted_wire()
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
    setup.owner.clock = lambda: NOW - timedelta(hours=1, minutes=40)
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
        _accepted_wire()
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
    "plan_session,hour,minute,allowed",
    [
        ("nxt_pre", 8, 20, True),
        ("nxt_pre", 8, 45, False),
        ("nxt_pre", 9, 0, False),
        ("nxt_after", 19, 54, True),
        ("nxt_after", 19, 55, False),
    ],
)
async def test_nxt_cancel_checks_p2_cancel_cutoff_at_the_send_edge(
    setup, monkeypatch, plan_session, hour, minute, allowed
):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    from app.services import kis_live_p2_adapter
    from app.services.execution_intent_gateway.decisions import ChildState

    intent = replace(
        setup.intent, venue="nxt", plan_venue="NXT", plan_session=plan_session
    )
    setup.owner.clock = lambda: datetime(
        2026, 11, 2, hour, minute, tzinfo=ZoneInfo("Asia/Seoul")
    )
    setup.registry.stage = "paused"
    setup.kill.mode = KillMode.GLOBAL_FREEZE
    monkeypatch.setattr(live, "_wire_account_ref", lambda: (setup.account, "NXT"))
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
    sent = []

    async def cancel(**kwargs):
        await kwargs["before_send"]()
        sent.append(True)
        _accepted_wire()
        return {"odno": "cancel-123"}

    monkeypatch.setattr(kis_live_p2_adapter, "cancel", cancel)
    request = CancelChild(
        action="cancel",
        intent_id=intent.intent_id,
        idempotency_key="cancel-key-1",
        target_idempotency_key="submit-key-1",
    )
    result = await setup.owner.cancel(intent, request, broker_order_id="123")
    assert bool(sent) is allowed
    assert result.accepted is allowed
    if not allowed:
        assert result.not_sent_reason == "session_closed"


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
