import ast
import hashlib
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest

from app.core.config import settings
from app.services.brokers.binance import live_account
from app.services.brokers.binance import live_account_tool as tool
from app.services.brokers.binance.live_fills.client import FillClient
from tests.mcp_server._registration_recorder import collect_profile_tools

pytestmark = pytest.mark.unit
ACCOUNT = hashlib.sha256(b"fixture-alias").hexdigest()

# Fixture fields follow the Binance Spot account and USD-M position, symbol
# configuration, open-order and open-algo-order response examples.
POSITION = {
    "symbol": "BTCUSDT",
    "positionSide": "BOTH",
    "positionAmt": "-0.00100000",
    "entryPrice": "90000.010000000000000001",
    "markPrice": "90100.00",
    "unRealizedProfit": "-0.09999999",
    "liquidationPrice": "180000.01",
    "updateTime": 1766110500000,
}
ORDER = {
    "symbol": "BTCUSDT",
    "side": "BUY",
    "type": "LIMIT",
    "price": "90110.10",
    "stopPrice": "0.00",
    "origQty": "0.00100000",
    "executedQty": "0.00001000",
    "time": 1766110500123,
}
ALGO = {
    "symbol": "BTCUSDT",
    "side": "BUY",
    "orderType": "STOP_MARKET",
    "price": "0.00",
    "triggerPrice": "90200.00",
    "quantity": "0.00100000",
    "reduceOnly": True,
    "createTime": 1766110500456,
    "updateTime": 1766110500789,
}


@pytest.fixture
def account(monkeypatch):
    monkeypatch.setattr(settings, "BINANCE_LIVE_ACCOUNT_READ_ENABLED", True)
    monkeypatch.setenv(live_account.KEY_ENV, "FixtureKey")
    monkeypatch.setenv(live_account.SECRET_ENV, "FixtureSecret")
    monkeypatch.setenv(live_account.FINGERPRINT_ENV, ACCOUNT)
    journal = AsyncMock(
        return_value={
            "claim:p4-fixture": {
                "key": "p4-fixture",
                "symbol": "BTCUSDT",
                "side": "SELL",
                "exit": False,
                "qty": "0.00100000",
            },
            "outcome:p4-fixture": {"qty": "0.00100000"},
        }
    )
    monkeypatch.setattr(live_account, "_p4_events", journal)
    bodies = {
        ("fapi.binance.com", "/fapi/v3/balance"): [
            {"asset": "USDT", "accountAlias": "fixture-alias"}
        ],
        ("fapi.binance.com", "/fapi/v3/positionRisk"): [
            POSITION,
            {**POSITION, "symbol": "XRPUSDT", "positionAmt": "0.0"},
        ],
        ("fapi.binance.com", "/fapi/v1/symbolConfig"): [
            {"symbol": "BTCUSDT", "leverage": 1, "marginType": "ISOLATED"}
        ],
        ("api.binance.com", "/api/v3/account"): {
            "uid": 123456789,
            "accountType": "SPOT",
            "updateTime": 1766110500010,
            "balances": [
                {"asset": "BTC", "free": "0.000000000000000001", "locked": "0.000"},
                {"asset": "ETH", "free": "0.00", "locked": "0.15"},
                {"asset": "USDT", "free": "0.00", "locked": "0.00"},
            ],
        },
        ("api.binance.com", "/api/v3/openOrders"): [
            {key: value for key, value in ORDER.items() if key != "stopPrice"}
        ],
        ("fapi.binance.com", "/fapi/v1/openOrders"): [{**ORDER, "reduceOnly": True}],
        ("fapi.binance.com", "/fapi/v1/openAlgoOrders"): [ALGO],
    }
    seen = []

    def respond(request):
        endpoint = (request.url.host, request.url.path)
        seen.append((request.method, *endpoint))
        body = bodies[endpoint]
        if isinstance(body, httpx.Response):
            return body
        return httpx.Response(200, json=body)

    def client(key, secret):
        return FillClient(key, secret, transport=httpx.MockTransport(respond))

    monkeypatch.setattr(live_account, "FillClient", client)
    return bodies, seen, journal


@pytest.mark.asyncio
async def test_registered_handler_reads_live_account(account):
    from fastmcp import Client, FastMCP

    bodies, seen, journal = account
    mcp = FastMCP("binance-account-test")
    tool.register(mcp)
    async with Client(mcp) as client:
        tools = await client.list_tools()
        assert [item.name for item in tools] == ["binance_live_get_account"]
        assert tools[0].annotations.readOnlyHint is True
        result = await client.call_tool("binance_live_get_account", {})
    response = result.data
    assert response["status"] == "verified"
    assert (
        datetime.fromisoformat(response["fetched_at"]).utcoffset().total_seconds() == 0
    )
    assert response["spot"]["balances"] == {
        "status": "ok",
        "data": [
            {"asset": "BTC", "free": "0.000000000000000001", "locked": "0.000"},
            {"asset": "ETH", "free": "0.00", "locked": "0.15"},
        ],
        "updateTime": 1766110500010,
    }
    assert response["spot"]["open_orders"]["data"] == [
        {**ORDER, "stopPrice": None, "reduceOnly": None, "updateTime": None}
    ]
    assert response["usdm"]["positions"]["data"] == [
        {
            **{k: v for k, v in POSITION.items() if k != "positionSide"},
            "side": "short",
            "leverage": "1",
            "marginType": "ISOLATED",
            "owner": "p4",
        }
    ]
    assert response["usdm"]["open_orders"]["data"] == [
        {**ORDER, "reduceOnly": True, "updateTime": None}
    ]
    assert response["usdm"]["open_algo_orders"]["data"] == [
        {
            "symbol": "BTCUSDT",
            "side": "BUY",
            "type": "STOP_MARKET",
            "price": "0.00",
            "stopPrice": "90200.00",
            "origQty": "0.00100000",
            "executedQty": None,
            "reduceOnly": True,
            "time": 1766110500456,
            "updateTime": 1766110500789,
        }
    ]
    assert set(seen) == {("GET", *endpoint) for endpoint in bodies}
    assert seen[0] == ("GET", "fapi.binance.com", "/fapi/v3/balance")
    journal.assert_awaited_once_with(ACCOUNT)
    assert "fixture-alias" not in str(response)
    assert "123456789" not in str(response)


@pytest.mark.parametrize(
    ("wire", "reason"),
    [
        ([{"asset": "USDT", "accountAlias": "wrong"}], "account_fingerprint_mismatch"),
        ([], "account_verification_failed"),
        (httpx.Response(503), "account_verification_failed"),
    ],
)
@pytest.mark.asyncio
async def test_unproved_account_returns_no_product_data(account, wire, reason):
    bodies, seen, journal = account
    bodies["fapi.binance.com", "/fapi/v3/balance"] = wire
    result = await tool.binance_live_get_account()
    assert result["status"] == "error"
    assert result["reason"] == reason
    assert set(result) == {"status", "reason", "fetched_at"}
    assert seen == [("GET", "fapi.binance.com", "/fapi/v3/balance")]
    journal.assert_not_awaited()


@pytest.mark.parametrize(
    ("host", "path", "product", "part"),
    [
        ("api.binance.com", "/api/v3/account", "spot", "balances"),
        ("api.binance.com", "/api/v3/openOrders", "spot", "open_orders"),
        ("fapi.binance.com", "/fapi/v3/positionRisk", "usdm", "positions"),
        ("fapi.binance.com", "/fapi/v1/symbolConfig", "usdm", "positions"),
        ("fapi.binance.com", "/fapi/v1/openOrders", "usdm", "open_orders"),
        ("fapi.binance.com", "/fapi/v1/openAlgoOrders", "usdm", "open_algo_orders"),
    ],
)
@pytest.mark.asyncio
async def test_failed_endpoint_does_not_hide_other_reads(
    account, host, path, product, part
):
    bodies, _, _ = account
    bodies[host, path] = httpx.Response(403, json={"msg": "untrusted body"})
    result = await tool.binance_live_get_account()
    for market in ("spot", "usdm"):
        for name, read in result[market].items():
            if (market, name) == (product, part):
                assert read == {"status": "error", "reason": "read_failed"}
            else:
                assert read["status"] == "ok"
                assert read["data"]
    assert "untrusted body" not in str(result)


@pytest.mark.asyncio
async def test_confirmed_empty_and_malformed_order_reads_are_distinct(account):
    bodies, _, _ = account
    bodies["api.binance.com", "/api/v3/openOrders"] = []
    bodies["fapi.binance.com", "/fapi/v1/openOrders"] = [{**ORDER, "price": 0.1}]
    result = await tool.binance_live_get_account()
    assert result["spot"]["open_orders"] == {"status": "ok", "data": []}
    assert result["usdm"]["open_orders"] == {"status": "error", "reason": "read_failed"}


@pytest.mark.parametrize(
    ("events", "amount", "owner"),
    [
        ({}, "-0.001", "manual"),
        (None, "-0.001", "unknown"),
        ("existing", "-0.002", "unknown"),
    ],
)
@pytest.mark.asyncio
async def test_owner_requires_readable_matching_journal(account, events, amount, owner):
    bodies, _, journal = account
    if events != "existing":
        journal.return_value = events
    bodies["fapi.binance.com", "/fapi/v3/positionRisk"] = [
        {**POSITION, "positionAmt": amount}
    ]
    result = await tool.binance_live_get_account()
    assert result["usdm"]["positions"]["data"][0]["owner"] == owner


@pytest.mark.asyncio
async def test_fully_closed_p4_claim_does_not_own_a_new_position(account):
    _, _, journal = account
    journal.return_value.update(
        {
            "claim:p4-exit": {
                "key": "p4-exit",
                "symbol": "BTCUSDT",
                "side": "BUY",
                "exit": True,
                "entry_key": "p4-fixture",
                "qty": "0.001",
            },
            "outcome:p4-exit": {"qty": "0.001"},
        }
    )
    result = await tool.binance_live_get_account()
    assert result["usdm"]["positions"]["data"][0]["owner"] == "manual"


@pytest.mark.asyncio
async def test_missing_settings_reply_uses_only_key_names(account, monkeypatch):
    _, seen, _ = account
    monkeypatch.delenv(live_account.KEY_ENV)
    monkeypatch.delenv(live_account.SECRET_ENV)
    monkeypatch.setenv(live_account.FINGERPRINT_ENV, "fixture-invalid")
    assert await tool.binance_live_get_account() == {
        "status": "error",
        "reason": "configuration_unavailable",
        "settings": [
            live_account.KEY_ENV,
            live_account.SECRET_ENV,
            live_account.FINGERPRINT_ENV,
        ],
    }
    assert not seen


@pytest.mark.parametrize("value", [None, "TRUE", "1", "true ", "true"])
def test_exact_env_gate_and_default_profile(monkeypatch, value):
    key = "BINANCE_LIVE_ACCOUNT_READ_ENABLED"
    if value is None:
        monkeypatch.delenv(key, raising=False)
    else:
        monkeypatch.setenv(key, value)
    enabled = getattr(type(settings)(_env_file=None), key)
    assert enabled is (value == "true")
    profiles = collect_profile_tools(monkeypatch, gates_enabled=enabled)
    assert {
        name for name, tools in profiles.items() if "binance_live_get_account" in tools
    } == ({"default"} if enabled else set())


def test_broker_import_closure_has_only_get_transport():
    root = Path(__file__).resolve().parents[2]
    pending = ["app.services.brokers.binance.live_account_tool"]
    visited = set()
    methods = []
    while pending:
        module = pending.pop()
        if module in visited:
            continue
        visited.add(module)
        tree = ast.parse(
            root.joinpath(*module.split(".")).with_suffix(".py").read_text()
        )
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                if node.module.startswith("app.services.brokers"):
                    pending.append(node.module)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr in {"build_request", "request"}:
                    methods.append(ast.literal_eval(node.args[0]))
                assert node.func.attr not in {"post", "delete", "put", "patch"}
    assert methods == ["GET"]
