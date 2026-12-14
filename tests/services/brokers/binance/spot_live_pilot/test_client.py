"""P7 readiness and recovery use only counted, fake GET requests."""

import hashlib
from decimal import Decimal

import httpx
import pytest

from app.services.brokers.binance.spot_live_pilot import client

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


def make_client(handler):
    return client.SpotClient(
        "FakeKey", "FakeSecret", FINGERPRINT, transport=httpx.MockTransport(handler)
    )


async def ready():
    return client.Account(FINGERPRINT, {})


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


async def test_unrelated_unicode_asset_does_not_disable_readiness():
    account = {
        **ACCOUNT,
        "balances": [
            {"asset": "币安人生", "free": "0"},
            {"asset": "BTC", "free": "1.25"},
        ],
    }

    def handler(request):
        return httpx.Response(
            200,
            json=PERMISSIONS
            if request.url.path.endswith("apiRestrictions")
            else account,
        )

    c = make_client(handler)
    try:
        assert (await c.readiness()).balances == {"BTC": Decimal("1.25")}
    finally:
        await c.aclose()


@pytest.mark.parametrize(
    "rows",
    [
        [{"asset": "BTC", "free": "1"}, {"asset": "BTC", "free": "2"}],
        [{"asset": "USDT", "free": "NaN"}],
    ],
)
async def test_tracked_balances_still_reject_duplicates_and_invalid_decimals(rows):
    account = {**ACCOUNT, "balances": rows}

    def handler(request):
        return httpx.Response(
            200,
            json=PERMISSIONS
            if request.url.path.endswith("apiRestrictions")
            else account,
        )

    c = make_client(handler)
    try:
        with pytest.raises(client.ClientError, match="account_balance_unknown"):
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


@pytest.mark.parametrize("method", ["POST", "DELETE"])
async def test_write_methods_are_unreachable_even_with_gate_and_confirm(
    monkeypatch, method
):
    requests = []
    c = make_client(lambda request: requests.append(request))
    monkeypatch.setenv("BINANCE_SPOT_LIVE_PILOT_ENABLED", "true")
    try:
        with pytest.raises(client.ClientError, match="unexpected_endpoint"):
            await c._request(
                method, "/api/v3/order", {}, request_id="one", confirm="one"
            )
        assert not requests and not hasattr(c, "submit") and not hasattr(c, "cancel")
        assert all(verb == "GET" for verb, _path in client.ENDPOINTS)
    finally:
        await c.aclose()


@pytest.mark.parametrize("method", ["POST", "DELETE"])
async def test_transport_itself_refuses_write_requests(method):
    requests = []
    transport = client._ScrubTransport(
        httpx.MockTransport(lambda request: requests.append(request))
    )
    try:
        with pytest.raises(client.ClientError, match="unexpected_request"):
            await transport.handle_async_request(
                httpx.Request(method, "https://api.binance.com/api/v3/order")
            )
        assert requests == []
    finally:
        await transport.aclose()


@pytest.mark.parametrize(
    "path",
    [
        "/fapi/v1/order",
        "/sapi/v1/asset/transfer",
        "/sapi/v1/capital/withdraw/apply",
        "/api/v3/order/test",
    ],
)
async def test_read_client_rejects_futures_transfer_and_withdraw_paths_without_wire(
    path,
):
    requests = []
    c = make_client(lambda request: requests.append(request))
    try:
        with pytest.raises(client.ClientError, match="unexpected_endpoint"):
            await c._request("GET", path, {})
        assert requests == []
    finally:
        await c.aclose()


async def test_signed_get_scrubs_query_and_key_after_transport(monkeypatch):
    requests = []

    def handler(request):
        requests.append(request)
        assert request.method == "GET" and request.url.host == "api.binance.com"
        assert request.headers["X-MBX-APIKEY"] == "FakeKey"
        assert "signature" in request.url.params
        return httpx.Response(200, json={"orderId": 123})

    c = make_client(handler)
    monkeypatch.setenv("BINANCE_SPOT_LIVE_PILOT_ENABLED", "true")
    monkeypatch.setattr(c, "readiness", ready)
    try:
        assert await c.get_order(
            "BTCUSDT", request_id="one", confirm="one", order_id=123
        ) == {"orderId": 123}
        assert len(requests) == 1 and not requests[0].url.query
        assert "X-MBX-APIKEY" not in requests[0].headers
    finally:
        await c.aclose()


async def test_p7_client_ast_allows_only_fixed_get_calls_and_no_send_methods():
    import ast
    from pathlib import Path

    tree = ast.parse(Path(client.__file__).read_text(encoding="utf-8"))
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
    requests = [
        node
        for node in calls
        if isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "self"
        and node.func.attr == "_request"
    ]
    assert requests and all(
        ast.literal_eval(node.args[0]) == "GET" for node in requests
    )
    sends = [
        node
        for node in calls
        if isinstance(node.func, ast.Attribute) and node.func.attr == "send"
    ]
    assert len(sends) == 1 and ast.unparse(sends[0].func) == "self._http.send"
    built = [
        node
        for node in calls
        if isinstance(node.func, ast.Attribute) and node.func.attr == "build_request"
    ]
    assert len(built) == 1 and ast.literal_eval(built[0].args[0]) == "GET"
    classes = [
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "SpotClient"
    ]
    assert len(classes) == 1
    assert not {"submit", "cancel"} & {
        node.name
        for node in classes[0].body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    assert client.HOST == "api.binance.com"
    assert client.ENDPOINTS == {
        ("GET", "/api/v3/order"),
        ("GET", "/api/v3/openOrders"),
        ("GET", "/api/v3/account"),
        ("GET", "/api/v3/myTrades"),
        ("GET", "/api/v3/exchangeInfo"),
        ("GET", "/sapi/v1/account/apiRestrictions"),
    }


async def test_p7_scope_has_no_operational_router_or_other_http_sender():
    import ast
    from pathlib import Path

    package = Path(client.__file__).parent
    root = package.parents[4]
    assert not (root / "app/routers/binance_spot_pilot.py").exists()
    assert not (package / "admission.py").exists()
    main = (root / "app/main.py").read_text(encoding="utf-8")
    middleware = (root / "app/middleware/auth.py").read_text(encoding="utf-8")
    assert "binance_spot_pilot" not in main
    assert "BINANCE_SPOT_PILOT_PATH_PREFIX" not in middleware
    for path in package.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(
                node.func, ast.Attribute
            ):
                continue
            assert node.func.attr not in {"post", "delete"}
            if node.func.attr == "send":
                assert (
                    path.name == "client.py"
                    and ast.unparse(node.func) == "self._http.send"
                )
