"""The KIS hook sees the account and venue actually put in the request."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.services.brokers.kis import domestic_orders
from app.services.brokers.kis.pre_send import DOMESTIC_SEND_CONTEXT


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "phase,expected",
    [
        ({"http_started": False, "response_seen": False}, "release_probe"),
        ({"http_started": True, "response_seen": False}, "record_indeterminate"),
        ({"http_started": True, "response_seen": True}, "record_reachable_error"),
    ],
)
async def test_live_deadline_keeps_breaker_phase_authority(
    monkeypatch, phase, expected
):
    from app.services.brokers.kis import base
    from app.services.brokers.kis.domestic_attempt import LiveSendDeadlineExceeded
    from tests.test_kis_base_rate_limit import _FastRetryClient

    breaker = SimpleNamespace(
        before_request=Mock(return_value="lease"),
        release_probe=Mock(),
        record_indeterminate=Mock(),
        record_reachable_error=Mock(),
    )
    monkeypatch.setattr(base, "get_kis_circuit_breaker", lambda: breaker)
    monkeypatch.setattr(base, "assert_broker_credentials_allowed", lambda *_: None)
    client = _FastRetryClient()

    async def expire(*args, **kwargs):
        kwargs["_phase"].update(phase)
        raise LiveSendDeadlineExceeded("deadline")

    monkeypatch.setattr(client, "_dispatch_rate_limited_with_headers", expire)
    with pytest.raises(LiveSendDeadlineExceeded):
        await client._request_with_rate_limit_with_headers(
            "POST",
            "https://kis.invalid/order",
            headers={},
            api_name="order_korea_stock",
        )
    for name in ("release_probe", "record_indeterminate", "record_reachable_error"):
        if name == expected:
            getattr(breaker, name).assert_called_once_with("lease")
        else:
            getattr(breaker, name).assert_not_called()


class Parent:
    _settings = SimpleNamespace(kis_account_no="12345678-90", kis_access_token="fake")
    _hdr_base = {}

    async def _ensure_token(self):
        pass

    def _kis_url(self, path):
        return "https://kis.invalid" + path

    async def _request_with_rate_limit(self, *args, **kwargs):
        body = kwargs["json_body"]
        await kwargs["pre_send_hook"]()
        assert self.seen == (
            body["CANO"],
            body["ACNT_PRDT_CD"],
            body["EXCG_ID_DVSN_CD"],
            body["ORD_QTY"],
            body["ORD_UNPR"],
            "005930",
            "buy",
            body.get("ORGN_ODNO"),
            body.get("KRX_FWDG_ORD_ORGNO"),
        )
        return {"rt_cd": "0", "output": {"ODNO": "123", "ORD_TMD": "090000"}}


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.parametrize("nxt_eligible,route", [(False, "KRX"), (True, "SOR")])
async def test_hook_sees_wire_account_and_route_only_during_hook(
    monkeypatch, cancel, nxt_eligible, route
):
    monkeypatch.setattr(
        domestic_orders, "is_nxt_eligible", AsyncMock(return_value=nxt_eligible)
    )
    parent = Parent()

    async def hook():
        parent.seen = DOMESTIC_SEND_CONTEXT.get()

    client = domestic_orders.DomesticOrderClient(parent)
    if cancel:
        await client.cancel_korea_order(
            "123",
            "005930",
            1,
            70000,
            "buy",
            krx_fwdg_ord_orgno="1",
            pre_send_hook=hook,
        )
    else:
        await client.order_korea_stock("005930", "buy", 1, 70000, pre_send_hook=hook)
    assert parent.seen == (
        "12345678",
        "90",
        route,
        "1",
        "70000",
        "005930",
        "buy",
        "123" if cancel else None,
        "1" if cancel else None,
    )
    assert DOMESTIC_SEND_CONTEXT.get() is None


@pytest.mark.asyncio
async def test_context_is_cleared_when_the_hook_refuses():
    async def refuse():
        assert DOMESTIC_SEND_CONTEXT.get() == (
            "account",
            "product",
            "KRX",
            "1",
            "70000",
            "005930",
            "buy",
            None,
            None,
        )
        raise ValueError("refused")

    hook = domestic_orders._domestic_send_context(
        refuse,
        cano="account",
        product="product",
        venue="KRX",
        quantity="1",
        price="70000",
        symbol="005930",
        side="buy",
    )
    with pytest.raises(ValueError, match="refused"):
        await hook()
    assert DOMESTIC_SEND_CONTEXT.get() is None


@pytest.mark.parametrize(
    "status,payload,expected",
    [
        (200, {"rt_cd": "1", "msg_cd": "REJECT", "output": {}}, True),
        (201, {"rt_cd": "9", "msg_cd": "REJECT"}, True),
        (400, {"rt_cd": "1", "msg_cd": "REJECT"}, False),
        (429, {"rt_cd": "1", "msg_cd": "REJECT"}, False),
        (500, {"rt_cd": "1", "msg_cd": "REJECT"}, False),
        (None, {"rt_cd": "1", "msg_cd": "REJECT"}, False),
        (200, {"msg_cd": "REJECT"}, False),
        (200, {"rt_cd": "10", "msg_cd": "REJECT"}, False),
        (200, {"rt_cd": "1", "msg_cd": ""}, False),
        (200, {"rt_cd": "1", "msg_cd": "REJECT", "output": {"odno": "123"}}, False),
        (200, {"rt_cd": "1", "msg_cd": "REJECT", "ODNO": "123"}, False),
        (200, {"rt_cd": "1", "msg_cd": "REJECT", "order_id": "123"}, False),
        (
            200,
            {"rt_cd": "1", "msg_cd": "REJECT", "output": {"order": {"ODNO": "123"}}},
            False,
        ),
        (200, {"rt_cd": "1", "msg_cd": "REJECT", "output": ["bad"]}, False),
    ],
)
def test_only_an_unambiguous_provider_rejection_proves_no_order(
    status, payload, expected
):
    from app.services.brokers.kis.domestic_attempt import explicit_rejection

    assert explicit_rejection(status, payload) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload,status,expected",
    [
        ({"rt_cd": "1", "msg_cd": "REJECT", "output": {}}, 200, "rejected"),
        ({"rt_cd": "1", "msg_cd": "REJECT", "output": {"ODNO": "123"}}, 200, "unknown"),
        ({"output": {"ODNO": "123"}}, 200, "unknown"),
        (
            {"rt_cd": "1", "msg_cd": "EGW00201", "output": {"ODNO": "123"}},
            200,
            "unknown",
        ),
        ({"rt_cd": "1", "msg_cd": "EGW00123", "output": {}}, 500, "unknown"),
    ],
)
async def test_domestic_response_only_proves_no_order_with_explicit_uncontradicted_rejection(
    monkeypatch, payload, status, expected
):
    from app.services.brokers.kis.domestic_attempt import domestic_attempt
    from app.services.brokers.kis.send_outcome import OrderSendOutcomeTracker

    monkeypatch.setattr(
        domestic_orders, "is_nxt_eligible", AsyncMock(return_value=False)
    )

    class ReplyParent(Parent):
        _token_manager = SimpleNamespace(clear_token=AsyncMock())

        async def _request_with_rate_limit(self, *args, **kwargs):
            tracker = kwargs["send_outcome"]
            attempt.dispatched()
            tracker.mark_dispatched()
            tracker.mark_http_response(status)
            tracker.protocol_evidence = {"status_code": status}
            return payload

    tracker = OrderSendOutcomeTracker()
    client = domestic_orders.DomesticOrderClient(ReplyParent())
    with domestic_attempt() as attempt:
        with pytest.raises(RuntimeError):
            await client.order_korea_stock(
                "005930", "buy", 1, 70000, send_outcome=tracker
            )
    assert attempt.state.value == expected


@pytest.mark.asyncio
async def test_second_edge_rejection_keeps_live_send_reservation(monkeypatch):
    from contextlib import asynccontextmanager

    from app.mcp_server.tooling import order_execution
    from app.services.execution_intent_gateway.kis_live_forwarder import _EdgeGate
    from app.services.order_send_intent_service import DuplicateOrderIntent
    from tests.test_rob750_mock_mirror_intent_release import _execute_kwargs

    reservations = set()

    @asynccontextmanager
    async def session():
        yield object()

    class Intents:
        def __init__(self, db):
            pass

        async def reserve(self, *, account_scope, idempotency_key, **kwargs):
            key = (account_scope, idempotency_key)
            if key in reservations:
                raise DuplicateOrderIntent()
            reservations.add(key)
            return 1

        async def release(self, *, account_scope, idempotency_key):
            reservations.remove((account_scope, idempotency_key))
            return 1

    gate = _EdgeGate(None, None, cancel=False)
    gate.passed = True  # an earlier POST has already crossed the edge

    async def second_attempt(**kwargs):
        await kwargs["pre_send_hook"]()

    monkeypatch.setattr(order_execution, "_order_session_factory", lambda: session)
    monkeypatch.setattr(order_execution, "OrderSendIntentService", Intents)
    monkeypatch.setattr(order_execution, "_execute_order", second_attempt)
    args = _execute_kwargs(key="same-live-key", is_mock=False)
    args["pre_send_hook"] = gate
    with pytest.raises(RuntimeError):
        await order_execution._execute_and_record(**args)
    assert ("kis_live", "same-live-key") in reservations
    with pytest.raises(DuplicateOrderIntent):
        await Intents(None).reserve(
            account_scope="kis_live", idempotency_key="same-live-key"
        )


@pytest.mark.parametrize(
    "status,payload,expected",
    [
        (200, {"rt_cd": "0", "output": {"ODNO": "000123"}}, "000123"),
        (200, {"rt_cd": "0", "output": {"ODNO": "123", "ORD_NO": "123"}}, "123"),
        (200, {"rt_cd": "0", "output": {"ODNO": "123", "ORD_NO": "0123"}}, None),
        (200, {"rt_cd": "0", "output": {"ODNO": "123", "ORD_NO": False}}, None),
        (
            200,
            {"rt_cd": "0", "output": {"ODNO": "123"}, "other": {"order_id": "456"}},
            None,
        ),
        (200, {"rt_cd": "0", "output": {}}, None),
        (200, {"rt_cd": 0, "output": {"ODNO": "123"}}, None),
        (500, {"rt_cd": "0", "output": {"ODNO": "123"}}, None),
        (200, {"rt_cd": "0", "output": {"ODNO": "123"}, "nested": [[]] * 300}, None),
    ],
)
def test_domestic_ack_requires_one_consistent_broker_identity(
    status, payload, expected
):
    from app.services.brokers.kis.domestic_attempt import parse_domestic_ack

    ack = parse_domestic_ack(status, payload)
    assert (ack.order_id if ack else None) == expected


def test_revoked_live_attempt_cannot_dispatch():
    from app.services.brokers.kis.domestic_attempt import (
        DomesticSendAttempt,
        LiveSendDeadlineExceeded,
    )

    attempt = DomesticSendAttempt()
    assert attempt.revoke()
    with pytest.raises(LiveSendDeadlineExceeded):
        attempt.dispatched()
    already_sent = DomesticSendAttempt()
    already_sent.dispatched()
    assert not already_sent.revoke()
