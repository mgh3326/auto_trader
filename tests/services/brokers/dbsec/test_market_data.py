"""Synthetic transport and static allowlist checks."""

import ast
import json
from datetime import UTC, date, datetime, time
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs

import httpx
import pytest

from app.services.brokers.dbsec import market_data as md

SYMBOL = "ZZ000001"
CONFIG = md.DBSECConfig("true", "fixture-key", "fixture-secret")


def test_static_destinations() -> None:
    tree = ast.parse(Path(md.__file__).read_text(encoding="utf-8"))
    declarations = {
        node.targets[0].id: node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
    }
    assert ast.literal_eval(declarations["TOKEN_PATH"]) == "/oauth2/token"
    assert (
        ast.literal_eval(declarations["REST_ORIGIN"])
        == "https://openapi.dbsec.co.kr:8443"
    )
    assert (
        ast.literal_eval(declarations["WS_URL"])
        == "wss://openapi.dbsec.co.kr:17070/websocket"
    )
    rest_paths = declarations["REST_PATHS"]
    assert isinstance(rest_paths, ast.Call)
    assert ast.literal_eval(rest_paths.args[0]) == {
        "FOPRICE": "/api/v1/quote/kr-futureoption/inquiry/price",
    }
    streams = declarations["NIGHT_FIELDS"]
    assert isinstance(streams, ast.Call)
    assert isinstance(streams.args[0], ast.Dict)
    assert [
        ast.literal_eval(key) for key in streams.args[0].keys if key is not None
    ] == ["F40", "F41"]


@pytest.mark.asyncio
async def test_oauth_then_day_quote() -> None:
    requests = []

    def send(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            assert request.url.path == "/oauth2/token"
            assert parse_qs(request.content.decode()) == {
                "grant_type": ["client_credentials"],
                "appkey": ["fixture-key"],
                "appsecretkey": ["fixture-secret"],
                "scope": ["oob"],
            }
            return httpx.Response(
                200, json={"access_token": "fixture-token", "expires_in": 300}
            )
        assert request.url.path == md.REST_PATHS["FOPRICE"]
        assert request.headers["authorization"] == "Bearer fixture-token"
        assert json.loads(request.content) == {
            "In": {"InputCondMrktDivCode": "KF", "InputIscd1": SYMBOL}
        }
        return httpx.Response(
            200,
            json={
                "rsp_cd": "00000",
                "Out": {"Prpr": "123.450", "unverified": "ignored"},
            },
        )

    client = md.DBSECClient(CONFIG, transport=httpx.MockTransport(send))

    async def issue() -> str:
        token, ttl = await client._issue_token()
        assert ttl == 300
        return token

    with patch.object(client, "_get_token", side_effect=issue):
        result = await client.day_quote(SYMBOL)
    assert len(requests) == 2
    assert result.provider_date is result.provider_time is None
    assert result.first_received_at.tzinfo is UTC
    assert result.values == {"Prpr": "123.450"}


@pytest.mark.asyncio
async def test_gate_and_host_before_token(monkeypatch: pytest.MonkeyPatch) -> None:
    client = md.DBSECClient(md.DBSECConfig("True", "fixture-key", "fixture-secret"))
    with patch.object(client, "_get_token", new_callable=AsyncMock) as token:
        with pytest.raises(md.DBSECError, match="^DBSEC_MARKETDATA_ENABLED$"):
            await client.day_quote(SYMBOL)
        token.assert_not_awaited()

    client = md.DBSECClient(CONFIG)
    monkeypatch.setattr(md, "REST_ORIGIN", "https://elsewhere.invalid:8443")
    monkeypatch.setattr(md, "WS_URL", "wss://elsewhere.invalid:17070/websocket")
    with patch.object(client, "_get_token", new_callable=AsyncMock) as token:
        with pytest.raises(md.DBSECError, match="destination rejected"):
            await client.day_quote(SYMBOL)
        with pytest.raises(md.DBSECError, match="destination rejected"):
            await anext(client.night_stream(SYMBOL))
        token.assert_not_awaited()


@pytest.mark.asyncio
async def test_rest_operation_and_redirect_rejected() -> None:
    sent = []

    def redirect(request: httpx.Request) -> httpx.Response:
        sent.append(str(request.url))
        return httpx.Response(307, headers={"location": "https://elsewhere.invalid/"})

    client = md.DBSECClient(CONFIG, transport=httpx.MockTransport(redirect))
    with pytest.raises(md.DBSECError, match="operation rejected"):
        await client._post("ACCOUNT")
    assert sent == []
    with pytest.raises(md.DBSECError, match="REST request failed"):
        await client._issue_token()
    assert sent == [md.REST_ORIGIN + "/oauth2/token"]


@pytest.mark.parametrize(
    ("api_id", "extra", "provider_date", "values"),
    [
        (
            "F40",
            {"BsopDate": "20261130", "prpr": "321.10"},
            date(2026, 11, 30),
            {"prpr": "321.10"},
        ),
        ("F41", {"bidp1": "321.10"}, None, {"bidp1": "321.10"}),
    ],
)
def test_night_provider_clock(api_id, extra, provider_date, values) -> None:
    received = datetime(2026, 11, 29, 15, 0, 1, tzinfo=UTC)
    message = {
        "header": {"tr_cd": api_id},
        "body": {"ShrnIscd": SYMBOL, "BsopHour": "000000", **extra},
    }
    assert md.decode_night(json.dumps(message), SYMBOL, received) == md.Observation(
        api_id, SYMBOL, received, provider_date, time(0), values
    )
    assert md.decode_night(json.dumps(message), "ZZ000002", received) is None


@pytest.mark.asyncio
async def test_night_subscription_and_stream(monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import aclosing, asynccontextmanager

    ws = AsyncMock()
    ws.__aiter__.return_value = [
        json.dumps({"header": {"rsp_cd": "00000"}}),
        json.dumps(
            {
                "header": {"tr_cd": "F40"},
                "body": {
                    "ShrnIscd": SYMBOL,
                    "BsopDate": "20261130",
                    "BsopHour": "000001",
                    "prpr": "125.15",
                },
            }
        ),
    ]

    @asynccontextmanager
    async def connection(url: str, *, proxy: None, max_size: int, logger):
        assert url == "wss://openapi.dbsec.co.kr:17070/websocket"
        assert proxy is None and max_size > 0
        assert logger is md._WS_LOGGER
        yield ws

    monkeypatch.setattr(md, "_NoRedirectConnection", connection)
    client = md.DBSECClient(CONFIG)
    with patch.object(
        client, "_get_token", new_callable=AsyncMock, return_value="fixture-token"
    ):
        async with aclosing(client.night_stream(SYMBOL)) as stream:
            events = [event async for event in stream]
    assert [event.values for event in events] == [{"prpr": "125.15"}]
    assert [json.loads(call.args[0]) for call in ws.send.await_args_list] == [
        {
            "header": {"token": "fixture-token", "tr_type": "1"},
            "body": {"tr_cd": api_id, "tr_key": f"EK{SYMBOL}"},
        }
        for api_id in ("F40", "F41")
    ]


def test_websocket_redirect_is_terminal() -> None:
    error = RuntimeError("synthetic handshake failure")
    connection = md._NoRedirectConnection(md.WS_URL, proxy=None)
    assert connection.process_redirect(error) is error
