"""Synthetic examples shaped by the Bithumb API reference."""

import ast
import hashlib
import json
from contextlib import aclosing
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import jwt
import pytest

from app.services.brokers.bithumb import client, stream
from app.services.brokers.bithumb.client import (
    BithumbError,
    Credentials,
    ReadEndpoint,
    Reader,
)
from app.services.brokers.bithumb.collect import (
    MARKETS,
    collect_private,
    collect_public,
)
from app.services.brokers.bithumb.observations import exact_json
from scripts import collect_bithumb

pytestmark = pytest.mark.unit
SECRET = "synthetic-secret-for-hs256-tests-only"
KEY = "synthetic-key"


def test_static_network_surface():
    # https://apidocs.bithumb.com/reference/주문-요청
    root = Path(client.__file__).parent
    readonly = {"__init__", "client", "collect", "observations", "stream"}
    # The live P5 pilot (hk 7392) shares the package; its modules are named
    # pilot*.py and are guarded by their own tests. This test pins the
    # read-only surface only, and that surface must not import the pilot.
    stems = {p.stem for p in root.glob("*.py")}
    assert readonly <= stems
    assert stems - readonly <= {s for s in stems if s.startswith("pilot")}
    trees = {
        stem: ast.parse((root / f"{stem}.py").read_text()) for stem in sorted(readonly)
    }
    for tree in trees.values():
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                assert ".pilot" not in node.module and not node.module.endswith("pilot")
    paths = {
        node.value
        for tree in trees.values()
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value.startswith(("/v", "https://", "wss://"))
    }
    assert paths == {
        "https://api.bithumb.com",
        "wss://ws-api.bithumb.com/websocket/v2/private",
        "/v1/orderbook",
        "/v1/trades/ticks",
        "/v1/candles/minutes/1",
        "/v1/market/virtual_asset_warning",
        "/v1/market/all",
        "/v1/accounts",
        "/v1/status/wallet",
        "/v1/orders/chance",
    }
    calls = [
        (module, node)
        for module, tree in trees.items()
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr
        in {"build_request", "request", "post", "delete", "put", "patch", "send"}
    ]
    assert [(module, node.func.attr) for module, node in calls] == [
        ("client", "build_request"),
        ("client", "send"),
        ("stream", "send"),
    ]
    assert ast.literal_eval(calls[0][1].args[0]) == "GET"


@pytest.fixture
def replay(monkeypatch):
    requests = []
    async_client = httpx.AsyncClient

    def send(request):
        requests.append(request)
        assert request.method == "GET"
        assert request.url.host == "api.bithumb.com"
        market = request.url.params.get("market") or request.url.params.get("markets")
        path = request.url.path
        # https://apidocs.bithumb.com/reference/호가-조회
        if path == "/v1/orderbook":
            assert market in MARKETS
            level = '{"ask_price":123.000000000000001,"bid_price":122,"ask_size":1.2,"bid_size":2.3}'
            return httpx.Response(
                200,
                text=(
                    '[{"market":' + json.dumps(market) + ',"timestamp":1750000000000,'
                    '"orderbook_units":[' + ",".join([level] * 30) + "]}]"
                ),
            )
        # https://apidocs.bithumb.com/reference/체결-내역-조회
        # https://apidocs.bithumb.com/reference/분minute-캔들-조회
        if path in ("/v1/trades/ticks", "/v1/candles/minutes/1"):
            return httpx.Response(
                200,
                json=[
                    {
                        "market": market,
                        "timestamp": 1750000000000,
                        "trade_price": 123,
                        **(
                            {"trade_volume": "1.23", "sequential_id": 11}
                            if path.endswith("ticks")
                            else {
                                "candle_date_time_utc": "2025-06-15T15:06:00",
                                "unit": 1,
                            }
                        ),
                    }
                ],
            )
        # https://apidocs.bithumb.com/reference/경보제-조회
        if path.endswith("virtual_asset_warning"):
            return httpx.Response(
                200,
                json=[
                    {
                        "market": "KRW-BTC",
                        "warning_type": "PRICE_SUDDEN_FLUCTUATION",
                        "warning_step": "DANGER",
                        "end_date": "2026-01-17 09:00:00",
                    }
                ],
            )
        # https://apidocs.bithumb.com/reference/거래-대상-목록-조회
        if path.endswith("market/all"):
            assert request.url.params["isDetails"] == "true"
            return httpx.Response(
                200,
                json=[{"market": code, "market_warning": "NONE"} for code in MARKETS],
            )
        # https://apidocs.bithumb.com/reference/전체-계좌-조회
        if path.endswith("accounts"):
            return httpx.Response(
                200, json=[{"currency": "BTC", "balance": "0.000000031"}]
            )
        # https://apidocs.bithumb.com/reference/입출금-현황
        if path.endswith("wallet"):
            return httpx.Response(
                200,
                json=[
                    {
                        "currency": "BTC",
                        "net_type": f"TEST{i}",
                        "wallet_state": state,
                        "block_updated_at": "2025-06-15T15:06:40+00:00",
                    }
                    for i, state in enumerate(
                        ("working", "withdraw_only", "deposit_only", "paused")
                    )
                ],
            )
        # https://apidocs.bithumb.com/reference/주문-가능-정보
        if path.endswith("orders/chance"):
            return httpx.Response(
                200,
                json={"market": {"id": market, "state": "active"}, "bid_fee": "0.0004"},
            )
        raise AssertionError(path)

    monkeypatch.setattr(
        client.httpx,
        "AsyncClient",
        lambda **kwargs: async_client(
            **kwargs,
            transport=httpx.MockTransport(send),
        ),
    )
    return requests


@pytest.mark.asyncio
async def test_public_observations(replay):
    async with Reader() as reader:
        rows = await collect_public(reader)
    book = rows[0]
    assert book.provider_time == datetime(2025, 6, 15, 15, 6, 40, tzinfo=UTC)
    assert book.first_received_at >= book.provider_time
    assert len(book.payload["orderbook_units"]) == 30
    assert '"123.000000000000001"' in exact_json(book.payload)
    assert [r.payload for r in rows if r.kind == "virtual_asset_warning"][-2:] == [
        [],
        [],
    ]
    assert all("Authorization" not in r.headers for r in replay)


def test_cli_dry_run_and_commit(replay, monkeypatch, capsys):
    writer = AsyncMock(return_value=15)
    monkeypatch.setattr(collect_bithumb, "append_observations", writer)
    monkeypatch.setattr("sys.argv", ["collect_bithumb", "public"])
    assert collect_bithumb.main() == 0
    assert json.loads(capsys.readouterr().out)["inserted"] == 0
    writer.assert_not_awaited()
    monkeypatch.setattr("sys.argv", ["collect_bithumb", "public", "--commit"])
    assert collect_bithumb.main() == 0
    writer.assert_awaited_once()
    assert json.loads(capsys.readouterr().out)["inserted"] == 15


@pytest.mark.asyncio
async def test_private_observations_and_jwt(replay):
    # https://apidocs.bithumb.com/docs/인증-토큰-생성하기
    async with Reader(Credentials(KEY, SECRET)) as reader:
        observations = await collect_private(reader)
    assert [
        row.payload["wallet_state"]
        for row in observations
        if row.kind == "wallet_status"
    ] == [
        "working",
        "withdraw_only",
        "deposit_only",
        "paused",
    ]
    nonces = set()
    for request in replay:
        claims = jwt.decode(
            request.headers["Authorization"].removeprefix("Bearer "),
            SECRET,
            algorithms=["HS256"],
        )
        assert claims["access_key"] == KEY
        assert isinstance(claims["timestamp"], int)
        nonces.add(claims["nonce"])
        if request.url.query:
            assert claims["query_hash"] == hashlib.sha512(request.url.query).hexdigest()
            assert claims["query_hash_alg"] == "SHA512"
        else:
            assert "query_hash" not in claims
    assert len(nonces) == len(replay)


@pytest.mark.asyncio
async def test_redirect_and_host_rejected_before_second_request(monkeypatch):
    requests = []
    async_client = httpx.AsyncClient

    def redirect(request):
        requests.append(request)
        return httpx.Response(302, headers={"Location": "https://unexpected.invalid/"})

    monkeypatch.setattr(
        client.httpx,
        "AsyncClient",
        lambda **kwargs: async_client(
            **kwargs,
            transport=httpx.MockTransport(redirect),
        ),
    )
    async with Reader() as reader:
        with pytest.raises(BithumbError, match="HTTP 302"):
            await reader.read(ReadEndpoint.ORDERBOOK)
        monkeypatch.setattr(
            client, "REST_ORIGIN", "https://api.bithumb.com.unexpected.invalid"
        )
        with pytest.raises(BithumbError, match="destination"):
            await reader.read(ReadEndpoint.ORDERBOOK)
        with pytest.raises(BithumbError, match="endpoint"):
            await reader.read("/v2/orders")
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_stream_reconnect_and_raw_file(monkeypatch, tmp_path):
    # https://apidocs.bithumb.com/reference/내-주문-및-체결-myorder
    # https://apidocs.bithumb.com/reference/내-자산-myasset
    frames = iter(
        [
            '{"type":"myOrder","code":"KRW-BTC","timestamp":1750000000000,"order_price":123.000000000000001}',
            '{"type":"myAsset","asset_timestamp":1750000000100,"timestamp":1750000000110,"assets":[]}',
        ]
    )
    subscriptions = []

    class Socket:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def send(self, message):
            subscriptions.append(json.loads(message))

        async def __aiter__(self):
            yield next(frames).encode()

    sleep = AsyncMock()
    monkeypatch.setattr(stream, "_connect_private", lambda _: Socket())
    monkeypatch.setattr(stream.asyncio, "sleep", sleep)
    path = tmp_path / "raw.jsonl"
    with stream.raw_output(path) as raw:
        async with aclosing(
            stream.private_observations(Credentials(KEY, SECRET), raw)
        ) as events:
            first = await anext(events)
            second = await anext(events)
    assert (first.kind, second.kind) == ("myOrder", "myAsset")
    assert '"123.000000000000001"' in exact_json(first.payload)
    assert [item["type"] for item in subscriptions[0] if "type" in item] == [
        "myOrder",
        "myAsset",
    ]
    assert subscriptions[0][0] != subscriptions[1][0]
    sleep.assert_awaited_once_with(1)
    assert path.stat().st_mode & 0o777 == 0o600
    assert len(path.read_text().splitlines()) == 2


def test_websocket_rejects_host_and_redirect(monkeypatch):
    sender = Credentials(KEY, SECRET)
    connection = stream._connect_private(sender)
    error = RuntimeError("redirect")
    assert connection.process_redirect(error) is error
    monkeypatch.setattr(
        stream, "PRIVATE_WS_URL", "wss://unexpected.invalid/websocket/v2/private"
    )
    with pytest.raises(BithumbError, match="destination"):
        stream._connect_private(sender)


@pytest.mark.asyncio
async def test_writer_routes_private_data_and_preserves_receipts(monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    from app.core import db
    from app.services.brokers.bithumb.observations import (
        Observation,
        append_observations,
    )

    receipt = datetime(2025, 6, 15, 15, 7, tzinfo=UTC)
    execute = AsyncMock(side_effect=[SimpleNamespace(rowcount=n) for n in (1, 0, 1)])
    transactions = []

    @asynccontextmanager
    async def begin():
        transactions.append("begin")
        yield SimpleNamespace(execute=execute)
        transactions.append("commit")

    monkeypatch.setattr(db, "AsyncSessionLocal", SimpleNamespace(begin=begin))
    trade = Observation(
        "trade",
        "KRW-BTC",
        receipt,
        receipt,
        {"trade_price": "123.000000000000001"},
        "1",
    )
    wallet = Observation(
        "wallet_status", None, None, receipt, {"wallet_state": "withdraw_only"}
    )
    assert await append_observations([trade, trade, wallet]) == 2
    assert transactions == ["begin", "commit"]
    first, duplicate, private = (call.args for call in execute.await_args_list)
    assert "research.bithumb_market_observations" in str(first[0])
    assert "ON CONFLICT (dedupe_key) DO NOTHING" in str(first[0])
    assert first[1] == duplicate[1]
    assert first[1]["first_received_at"] == receipt
    assert json.loads(first[1]["payload"]) == {"trade_price": "123.000000000000001"}
    assert "research.bithumb_private_observations" in str(private[0])
    assert private[1]["dedupe_key"] is None
