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
    read.assert_awaited_once_with(
        market="kr", include_current_price=True, inventory_only=True
    )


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

        async def cached_impl(*, market, include_current_price, inventory_only):
            assert market == "kr"
            assert include_current_price is True
            assert inventory_only is True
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


def _snapshot_holding(symbol, **overrides):
    return {
        "holdingId": symbol,
        "accountId": "fixture-private-account",
        "source": "kis",
        "accountKind": "live",
        "symbol": symbol,
        "market": "KR",
        "assetType": "equity",
        "assetCategory": "kr_stock",
        "displayName": symbol,
        "quantity": 1,
        "currency": "KRW",
        **overrides,
    }


def _stub_snapshot(monkeypatch, holdings, warnings=(), warning_kinds=()):
    cache = AsyncMock()
    cache.usable = True
    cache.get_or_fetch.return_value = {
        "schema_version": 2,
        "holdings_warning_kinds": list(warning_kinds),
        "response": {
            "homeSummary": {
                "includedSources": [],
                "excludedSources": [],
                "totalValueKrw": 0,
            },
            "accounts": [],
            "holdings": holdings,
            "groupedHoldings": [],
            "meta": {"warnings": list(warnings)},
        },
    }
    monkeypatch.setattr(
        portfolio_holdings, "get_shared_portfolio_snapshot_cache", lambda: cache
    )
    monkeypatch.setattr(
        portfolio_holdings,
        "apply_position_protection",
        AsyncMock(side_effect=lambda position, **_: position),
    )
    return cache


@pytest.mark.asyncio
async def test_http_inventory_keeps_small_and_unpriced_snapshot_holdings(
    client, monkeypatch
):
    cache = _stub_snapshot(
        monkeypatch,
        [
            _snapshot_holding("111111", valueNative=1000, pnlKrw=0, pnlRate=0),
            _snapshot_holding("222222", source="toss_manual", accountKind="manual"),
        ],
        warnings=[
            {"source": "upbit", "message": "crypto holdings unavailable"},
            {"source": "kis", "message": "USD cash unavailable"},
            {"source": "manual_unknown", "message": "manual holdings unavailable"},
        ],
        warning_kinds=["holdings", "auxiliary", "holdings"],
    )
    monkeypatch.setattr(
        portfolio_holdings,
        "_fetch_price_map_for_positions",
        AsyncMock(
            return_value=(
                {},
                [
                    {
                        "source": "kis+yahoo",
                        "stage": "current_price",
                        "market": "kr",
                        "symbol": "222222",
                        "error": "quote unavailable",
                    }
                ],
                {("equity_kr", "222222"): "quote unavailable"},
                {},
            )
        ),
    )

    response = await client.get(PATH, headers=TOKEN)
    assert response.status_code == 200
    accounts = {account["account"]: account for account in response.json()["accounts"]}
    assert set(accounts) == {"kis_live", "manual"}
    assert accounts["kis_live"]["status"] == "ok"
    (small,) = accounts["kis_live"]["positions"]
    assert small["symbol"] == "111111"
    assert small["evaluation_amount"] == "1000.0"
    assert small["currency"] == "KRW"
    assert small["average_cost"] is None
    (unpriced,) = accounts["manual"]["positions"]
    assert unpriced["symbol"] == "222222"
    assert unpriced["current_price"] is None
    assert accounts["manual"]["error_class"] == "read_failed"
    cache.get_or_fetch.assert_awaited_once()


@pytest.mark.asyncio
async def test_http_crypto_cold_candles_cannot_upsert(client, monkeypatch):
    from contextlib import asynccontextmanager

    import pandas as pd

    from app.core import db
    from app.mcp_server.tooling import market_data_indicators
    from app.services.daily_candles import converters, repository

    _stub_snapshot(
        monkeypatch,
        [
            _snapshot_holding(
                "KRW-BTC",
                source="upbit",
                market="CRYPTO",
                assetType="crypto",
                assetCategory="crypto",
                valueNative=10000,
            ),
        ],
    )
    monkeypatch.setattr(
        portfolio_holdings,
        "_fetch_price_map_for_positions",
        AsyncMock(return_value=({("crypto", "KRW-BTC"): 10000}, [], {}, {})),
    )
    monkeypatch.setattr(
        portfolio_holdings,
        "_resolve_crypto_instrument_ids_for_holdings",
        AsyncMock(return_value={"KRW-BTC": 1}),
    )
    repo = AsyncMock()
    repo.fetch_recent_crypto_by_instrument_id.return_value = []
    session = AsyncMock()

    @asynccontextmanager
    async def session_factory():
        yield session

    monkeypatch.setattr(db, "AsyncSessionLocal", session_factory)
    monkeypatch.setattr(repository, "DailyCandlesRepository", lambda **_: repo)
    candles = AsyncMock(return_value=pd.DataFrame({"close": [10000]}))
    monkeypatch.setattr(market_data_indicators.upbit_service, "fetch_ohlcv", candles)
    monkeypatch.setattr(converters, "frame_to_rows", lambda *_, **__: [object()])
    monkeypatch.setattr(
        market_data_indicators, "_rows_to_frame", lambda _: pd.DataFrame()
    )

    response = await client.get(PATH, params={"market": "crypto"}, headers=TOKEN)
    assert response.status_code == 200
    assert response.json()["accounts"][0]["positions"][0]["symbol"] == "KRW-BTC"
    repo.upsert_crypto_rows_by_instrument_id.assert_not_awaited()
    session.commit.assert_not_awaited()
    candles.assert_not_awaited()
