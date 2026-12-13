"""P7 transport tests use only a counted, documented-shape fake exchange."""

import hashlib
import time
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from urllib.parse import parse_qs

import httpx
import pytest

from app.services.brokers.binance.spot_live_pilot import client
from app.services.brokers.binance.spot_live_pilot.journal import OrderClaim

pytestmark = pytest.mark.asyncio
FINGERPRINT = hashlib.sha256(b"123").hexdigest()
PERMISSIONS = {
    "enableWithdrawals": False,
    "enableMargin": False,
    "enableFutures": True,
    "enablePortfolioMarginTrading": False,
    "enableInternalTransfer": False,
    "permitsUniversalTransfer": True,
    "enableSpotAndMarginTrading": True,
}
ACCOUNT = {"uid": 123, "accountType": "SPOT", "canTrade": True, "balances": []}


def claim():
    return OrderClaim(
        "ticket-1",
        "BTCUSDT",
        "BUY",
        "board",
        "GTC",
        Decimal("100"),
        Decimal("1"),
        "written rationale",
        None,
        {},
    )


def make_client(handler):
    return client.SpotClient(
        "FakeKey", "FakeSecret", FINGERPRINT, transport=httpx.MockTransport(handler)
    )


async def ready():
    return client.Account(FINGERPRINT, {})


async def yes():
    return client.SendPermit(time.monotonic(), client._kst_today())


async def no():
    return False


async def test_exact_endpoint_allowlist_rejects_test_order_without_wire():
    requests = []
    c = make_client(lambda request: requests.append(request))
    try:
        with pytest.raises(client.ClientError, match="unexpected_endpoint"):
            await c._request("POST", "/api/v3/order/test", {})
        assert requests == []
        assert client.ENDPOINTS == {
            ("POST", "/api/v3/order"),
            ("DELETE", "/api/v3/order"),
            ("GET", "/api/v3/order"),
            ("GET", "/api/v3/openOrders"),
            ("GET", "/api/v3/account"),
            ("GET", "/api/v3/myTrades"),
            ("GET", "/api/v3/ticker/bookTicker"),
            ("GET", "/api/v3/exchangeInfo"),
            ("GET", "/sapi/v1/account/apiRestrictions"),
        }
    finally:
        await c.aclose()


@pytest.mark.parametrize("side", ["BUY", "SELL"])
async def test_disabled_bnb_cannot_reach_transport(monkeypatch, side):
    requests = []
    c = make_client(lambda request: requests.append(request))
    monkeypatch.setenv("BINANCE_SPOT_LIVE_PILOT_ENABLED", "true")
    try:
        with pytest.raises(client.ClientError, match="bnb_fee_bound_unproven"):
            await c.submit(
                replace(claim(), symbol="BNBUSDT", side=side),
                confirm="ticket-1",
                before_send=yes,
            )
        assert requests == []
    finally:
        await c.aclose()


@pytest.mark.parametrize(
    "setting,confirm", [("false", "ticket-1"), ("TRUE", "ticket-1"), ("true", "wrong")]
)
async def test_order_gate_precedes_any_order_wire(monkeypatch, setting, confirm):
    requests = []
    c = make_client(lambda request: requests.append(request))
    monkeypatch.setenv("BINANCE_SPOT_LIVE_PILOT_ENABLED", setting)
    monkeypatch.setattr(c, "readiness", ready)
    try:
        with pytest.raises(client.ClientError, match="order_gate_closed"):
            await c.submit(claim(), confirm=confirm, before_send=yes)
        assert requests == []
    finally:
        await c.aclose()


async def test_shared_futures_and_universal_transfer_permissions_are_accepted():
    requests = []

    def handler(request):
        requests.append(request.url.path)
        payload = (
            PERMISSIONS if request.url.path.endswith("apiRestrictions") else ACCOUNT
        )
        return httpx.Response(200, json=payload)

    c = make_client(handler)
    try:
        result = await c.readiness()
        assert result.fingerprint == FINGERPRINT
        assert requests == ["/sapi/v1/account/apiRestrictions", "/api/v3/account"]
    finally:
        await c.aclose()


@pytest.mark.parametrize(
    "flag",
    [
        "enableWithdrawals",
        "enableMargin",
        "enablePortfolioMarginTrading",
        "enableInternalTransfer",
    ],
)
async def test_unsafe_key_permission_is_refused(flag):
    c = make_client(
        lambda _request: httpx.Response(200, json={**PERMISSIONS, flag: True})
    )
    try:
        with pytest.raises(client.ClientError, match="key_permissions_refused"):
            await c.readiness()
    finally:
        await c.aclose()


@pytest.mark.parametrize("field", list(PERMISSIONS))
async def test_missing_key_permission_field_is_refused(field):
    permissions = {key: value for key, value in PERMISSIONS.items() if key != field}
    c = make_client(lambda _request: httpx.Response(200, json=permissions))
    try:
        with pytest.raises(client.ClientError):
            await c.readiness()
    finally:
        await c.aclose()


async def test_account_fingerprint_mismatch_refuses_readiness():
    def handler(request):
        payload = (
            PERMISSIONS
            if request.url.path.endswith("apiRestrictions")
            else {**ACCOUNT, "uid": 124}
        )
        return httpx.Response(200, json=payload)

    c = make_client(handler)
    try:
        with pytest.raises(client.ClientError, match="account_fingerprint_mismatch"):
            await c.readiness()
    finally:
        await c.aclose()


async def test_trade_pagination_starts_at_oldest_id(monkeypatch):
    starts = []

    def handler(request):
        start = int(request.url.params["fromId"])
        starts.append(start)
        rows = [{"id": item} for item in range(1000)] if start == 0 else [{"id": 1000}]
        return httpx.Response(200, json=rows)

    c = make_client(handler)
    monkeypatch.setattr(c, "readiness", ready)
    try:
        rows = await c.trades("BTCUSDT", 123)
        assert starts == [0, 1000]
        assert len(rows) == 1001
    finally:
        await c.aclose()


async def test_send_fence_allows_only_one_post_and_scrubs_request(monkeypatch):
    requests = []

    def handler(request):
        requests.append(request)
        assert request.url.host == "api.binance.com"
        assert request.headers["X-MBX-APIKEY"] == "FakeKey"
        body = parse_qs(request.content.decode())
        assert body["newClientOrderId"] == [claim().key]
        assert body["type"] == ["LIMIT"] and body["timeInForce"] == ["GTC"]
        assert "signature" in body
        return httpx.Response(200, json={"orderId": 1})

    c = make_client(handler)
    monkeypatch.setenv("BINANCE_SPOT_LIVE_PILOT_ENABLED", "true")
    monkeypatch.setattr(c, "readiness", ready)
    sent = False

    async def fence():
        nonlocal sent
        if sent:
            return False
        sent = True
        return client.SendPermit(time.monotonic(), client._kst_today())

    try:
        assert await c.submit(claim(), confirm="ticket-1", before_send=fence) == {
            "orderId": 1
        }
        with pytest.raises(client.ClientError, match="dispatch_fence_refused"):
            await c.submit(claim(), confirm="ticket-1", before_send=fence)
        assert len(requests) == 1
        assert "X-MBX-APIKEY" not in requests[0].headers
    finally:
        await c.aclose()


async def test_gate_is_rechecked_after_the_fence(monkeypatch):
    requests = []
    c = make_client(lambda request: requests.append(request))
    monkeypatch.setenv("BINANCE_SPOT_LIVE_PILOT_ENABLED", "true")
    monkeypatch.setattr(c, "readiness", ready)

    async def fence():
        monkeypatch.setenv("BINANCE_SPOT_LIVE_PILOT_ENABLED", "false")
        return client.SendPermit(time.monotonic(), client._kst_today())

    try:
        with pytest.raises(client.ClientError, match="order_gate_closed"):
            await c.submit(claim(), confirm="ticket-1", before_send=fence)
        assert requests == []
    finally:
        await c.aclose()


async def test_book_can_expire_while_the_dispatch_marker_commits(monkeypatch):
    requests = []
    c = make_client(lambda request: requests.append(request))
    monkeypatch.setenv("BINANCE_SPOT_LIVE_PILOT_ENABLED", "true")
    monkeypatch.setattr(c, "readiness", ready)

    async def stale():
        return client.SendPermit(time.monotonic() - 6, client._kst_today())

    try:
        with pytest.raises(client.ClientError, match="dispatch_fence_refused"):
            await c.submit(claim(), confirm="ticket-1", before_send=stale)
        assert requests == []
    finally:
        await c.aclose()


async def test_kst_day_cannot_change_after_dispatch_fence(monkeypatch):
    requests = []
    c = make_client(lambda request: requests.append(request))
    monkeypatch.setenv("BINANCE_SPOT_LIVE_PILOT_ENABLED", "true")
    monkeypatch.setattr(c, "readiness", ready)
    yesterday = client._kst_today() - timedelta(days=1)

    async def prior_day():
        return client.SendPermit(time.monotonic(), yesterday)

    try:
        with pytest.raises(client.ClientError, match="dispatch_fence_refused"):
            await c.submit(claim(), confirm="ticket-1", before_send=prior_day)
        assert requests == []
    finally:
        await c.aclose()


async def test_cancel_requires_one_committed_cancel_fence(monkeypatch):
    requests = []

    def handler(request):
        requests.append(request)
        body = parse_qs(request.content.decode())
        assert request.method == "DELETE"
        assert body["orderId"] == ["123"]
        assert body["newClientOrderId"][0].startswith("p7c-")
        return httpx.Response(200, json={"orderId": 123})

    c = make_client(handler)
    monkeypatch.setenv("BINANCE_SPOT_LIVE_PILOT_ENABLED", "true")
    monkeypatch.setattr(c, "readiness", ready)
    sent = False

    async def fence():
        nonlocal sent
        if sent:
            return False
        sent = True
        return True

    try:
        args = {
            "request_id": "cancel-1",
            "confirm": "cancel-1",
            "symbol": "BTCUSDT",
            "order_id": 123,
            "before_send": fence,
        }
        await c.cancel(**args)
        with pytest.raises(client.ClientError, match="dispatch_fence_refused"):
            await c.cancel(**args)
        assert len(requests) == 1
    finally:
        await c.aclose()


async def test_cancel_gate_change_after_dispatch_is_a_proven_local_refusal(monkeypatch):
    requests = []
    c = make_client(lambda request: requests.append(request))
    monkeypatch.setenv("BINANCE_SPOT_LIVE_PILOT_ENABLED", "true")
    monkeypatch.setattr(c, "readiness", ready)

    async def fence():
        monkeypatch.setenv("BINANCE_SPOT_LIVE_PILOT_ENABLED", "false")
        return True

    try:
        with pytest.raises(client.PreWireRefused, match="order_gate_closed"):
            await c.cancel(
                request_id="cancel-1",
                confirm="cancel-1",
                symbol="BTCUSDT",
                order_id=123,
                before_send=fence,
            )
        assert requests == []
    finally:
        await c.aclose()


async def test_cancel_is_signed_after_a_slow_pre_send_fence(monkeypatch):
    clock_ns = [1_800_000_000_000_000_000]
    observed = []

    def handler(request):
        body = parse_qs(request.content.decode())
        observed.append((int(body["timestamp"][0]), clock_ns[0] // 1_000_000))
        return httpx.Response(200, json={"orderId": 123})

    c = make_client(handler)
    monkeypatch.setenv("BINANCE_SPOT_LIVE_PILOT_ENABLED", "true")
    monkeypatch.setattr(c, "readiness", ready)
    monkeypatch.setattr(client.time, "time_ns", lambda: clock_ns[0])

    async def fence():
        clock_ns[0] += 6_000_000_000
        return True

    try:
        await c.cancel(
            request_id="cancel-1",
            confirm="cancel-1",
            symbol="BTCUSDT",
            order_id=123,
            before_send=fence,
        )
        assert observed == [(clock_ns[0] // 1_000_000, clock_ns[0] // 1_000_000)]
    finally:
        await c.aclose()


@pytest.mark.parametrize("failure", ["timeout", "server", "unreadable"])
async def test_ambiguous_send_never_retries(monkeypatch, failure):
    requests = []

    def handler(request):
        requests.append(request)
        if failure == "timeout":
            raise httpx.ReadTimeout("synthetic", request=request)
        if failure == "server":
            return httpx.Response(503, json={})
        return httpx.Response(200, text="not-json")

    c = make_client(handler)
    monkeypatch.setenv("BINANCE_SPOT_LIVE_PILOT_ENABLED", "true")
    monkeypatch.setattr(c, "readiness", ready)
    try:
        with pytest.raises(client.ClientError, match="send_uncertain") as caught:
            await c.submit(claim(), confirm="ticket-1", before_send=yes)
        assert caught.value.__context__ is None
        with pytest.raises(client.ClientError, match="dispatch_fence_refused"):
            await c.submit(claim(), confirm="ticket-1", before_send=no)
        assert len(requests) == 1
    finally:
        await c.aclose()
