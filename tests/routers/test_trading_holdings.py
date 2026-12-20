import ast
import asyncio
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock

import fakeredis.aioredis
import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.mcp_server.tooling import portfolio_holdings
from app.middleware import auth
from app.routers import trading_holdings
from app.services.portfolio_snapshot_cache import PortfolioSnapshotCache

PATH = "/trading/api/holdings"
TOKEN = {"X-Retro-Read-Token": "fixture-token"}


@pytest_asyncio.fixture
async def client(monkeypatch):
    monkeypatch.setattr(settings, "HOLDINGS_READ_ENABLED", True)
    monkeypatch.setattr(settings, "RETRO_API_READ_TOKEN", TOKEN["X-Retro-Read-Token"])

    def forbidden():
        pytest.fail("HTTP route opened a database session")

    monkeypatch.setattr(auth, "AsyncSessionLocal", forbidden)
    app = FastAPI()
    app.include_router(trading_holdings.router)
    app.add_middleware(auth.AuthMiddleware)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as http:
        yield http


@pytest.mark.parametrize(
    ("enabled", "configured", "method", "header", "status"),
    [
        (False, "fixture-token", "GET", TOKEN, 404),
        (True, "", "GET", TOKEN, 403),
        (True, "fixture-token", "GET", {}, 401),
        (True, "fixture-token", "GET", {"X-Retro-Read-Token": "wrong"}, 401),
        (True, "fixture-token", "POST", TOKEN, 404),
    ],
)
@pytest.mark.asyncio
async def test_gate(client, monkeypatch, enabled, configured, method, header, status):
    monkeypatch.setattr(settings, "HOLDINGS_READ_ENABLED", enabled)
    monkeypatch.setattr(settings, "RETRO_API_READ_TOKEN", configured)
    read = AsyncMock()
    monkeypatch.setattr(portfolio_holdings, "_get_holdings_impl", read)
    response = await client.request(
        method, PATH, headers={**header, "Cookie": "session_token=fake"}
    )
    assert response.status_code == status
    read.assert_not_called()


@pytest.mark.asyncio
async def test_projection(client, monkeypatch):
    read = AsyncMock(
        return_value={
            "errors": [],
            "accounts": [
                {
                    "account_mode": "kis_live",
                    "account_number": "11112222",
                    "positions": [
                        {
                            "symbol": "005930",
                            "quantity": Decimal("1.000000000000000001"),
                            "avg_buy_price": "123.456",
                            "profit_loss": 0,
                            "api_key": "credential-fixture",
                        }
                    ],
                },
                {
                    "account": "33334444",
                    "account_mode": "toss_api",
                    "positions": [{"symbol": "000660", "quantity": 2}],
                },
            ],
        }
    )
    monkeypatch.setattr(portfolio_holdings, "_get_holdings_impl", read)
    response = await client.get(PATH, headers=TOKEN)
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    payload = response.json()
    assert payload["market"] == "kr"
    assert payload["cache_age_seconds"] is None
    kis, toss = payload["accounts"]
    assert kis == {
        "account": "kis_live",
        "status": "ok",
        "error_class": None,
        "positions": [
            {
                "symbol": "005930",
                "name": None,
                "quantity": "1.000000000000000001",
                "average_cost": "123.456",
                "current_price": None,
                "evaluation_amount": None,
                "profit_loss": "0",
                "profit_rate": None,
                "currency": None,
                "price_as_of": None,
            }
        ],
    }
    assert toss["account"] == "toss_live"
    assert toss["positions"][0]["quantity"] == "2"
    for private in ("11112222", "33334444", "credential-fixture"):
        assert private not in response.text
    read.assert_awaited_once_with(market="kr", include_current_price=True)


@pytest.mark.asyncio
async def test_concurrent_http_requests_share_rob1310_read(client, monkeypatch):
    owner_entered = asyncio.Event()
    follower_entered = asyncio.Event()
    release = asyncio.Event()

    async def broker():
        owner_entered.set()
        await release.wait()
        return {"accounts": [], "errors": []}

    read = AsyncMock(side_effect=broker)
    async with fakeredis.aioredis.FakeRedis(decode_responses=True) as redis:
        caches = [
            PortfolioSnapshotCache(redis_client=redis, ttl_seconds=5) for _ in range(2)
        ]

        async def cached_impl(*, market, include_current_price):
            assert market == "kr"
            assert include_current_price is True
            cache = caches.pop(0)
            if not caches:
                follower_entered.set()
            return await cache.get_or_fetch("shared-holdings-test", read)

        monkeypatch.setattr(portfolio_holdings, "_get_holdings_impl", cached_impl)
        async with asyncio.timeout(25), asyncio.TaskGroup() as requests:
            first = requests.create_task(client.get(PATH, headers=TOKEN))
            await owner_entered.wait()
            second = requests.create_task(client.get(PATH, headers=TOKEN))
            await follower_entered.wait()
            assert read.await_count == 1
            release.set()

    for request in (first, second):
        response = request.result()
        assert response.status_code == 200
        assert response.json()["cache_age_seconds"] is None
    assert read.await_count == 1


@pytest.mark.parametrize("throws", [False, True])
@pytest.mark.asyncio
async def test_errors_are_redacted_and_not_cached(client, monkeypatch, throws):
    failure = (
        RuntimeError("credential-fixture")
        if throws
        else {"errors": [{"source": "toss_api", "error": "credential-fixture"}]}
    )
    read = AsyncMock(side_effect=[failure, {"accounts": [], "errors": []}])
    monkeypatch.setattr(portfolio_holdings, "_get_holdings_impl", read)
    failed = await client.get(PATH, headers=TOKEN)
    assert "credential-fixture" not in failed.text
    assert failed.json()["accounts"] == [
        {
            "account": "unknown" if throws else "toss_live",
            "status": "error",
            "error_class": "read_failed",
            "positions": [],
        }
    ]
    assert (await client.get(PATH, headers=TOKEN)).json()["accounts"] == []
    assert read.await_count == 2


def test_route_read_boundary():
    module = ast.parse(Path(trading_holdings.__file__).read_text())
    allowed = {
        "asyncio",
        "dataclasses",
        "datetime",
        "decimal",
        "time",
        "typing",
        "fastapi",
        "app.mcp_server.tooling.portfolio_holdings",
    }
    imports = set()
    for node in ast.walk(module):
        if isinstance(node, ast.Import):
            imports.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imports.add(node.module)
            if node.module == "app.mcp_server.tooling.portfolio_holdings":
                assert [alias.name for alias in node.names] == ["_get_holdings_impl"]
    assert imports <= allowed
    assert {
        method for route in trading_holdings.router.routes for method in route.methods
    } == {"GET"}
