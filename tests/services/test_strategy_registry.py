from decimal import Decimal

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from app.core.config import settings
from app.core.db import get_db
from app.middleware.auth import AuthMiddleware
from app.routers.strategy_registry import PATH, router
from app.services.strategy_registry import (
    StrategyMetrics,
    qualifies_for_live_candidate,
    watchlist_symbol,
)

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({}, True),
        ({"trades": 99}, False),
        ({"profit_factor_after_cost": "1.1999"}, False),
        ({"backtest_bundles": 5}, False),
        ({"backtest_bundles": 0, "passed_backtest_bundles": 0}, False),
    ],
)
def test_backtest_path(overrides, expected):
    metrics = StrategyMetrics.model_validate(
        {
            "profit_factor_after_cost": "1.2",
            "trades": 100,
            "backtest_bundles": 4,
            "passed_backtest_bundles": 2,
            **overrides,
        }
    )
    assert qualifies_for_live_candidate(metrics) is expected


@pytest.mark.parametrize(
    ("round_trip", "expectancy", "expected"),
    [
        (True, "0.00001", True),
        (False, "1", False),
        (True, "0", False),
        (True, "-1", False),
    ],
)
def test_mock_path_has_no_minimum_sample(round_trip, expectancy, expected):
    metrics = StrategyMetrics(
        mock_round_trip_succeeded=round_trip,
        expectancy_after_cost=Decimal(expectancy),
        trades=1,
    )
    assert qualifies_for_live_candidate(metrics) is expected


@pytest.mark.parametrize(
    ("market", "symbol", "expected"),
    [
        ("kr", "005930", "005930"),
        ("us_day", "brk-b", "BRK.B"),
        ("us_day", "BRK/B", "BRK.B"),
        ("upbit", "btc", "KRW-BTC"),
        ("binance", "btcusdt", "BTCUSDT"),
    ],
)
def test_market_symbols(market, symbol, expected):
    assert watchlist_symbol(market, symbol) == expected


@pytest.mark.parametrize("budget", ["1500000", "3000001", "10000000"])
def test_per_symbol_budget_has_no_market_total_bound(budget):
    from app.services.strategy_registry import WatchEntry

    assert WatchEntry(budget_krw=Decimal(budget)).budget_krw == Decimal(budget)


@pytest.mark.parametrize("budget", ["0", "-1"])
def test_per_symbol_budget_must_be_positive(budget):
    from app.services.strategy_registry import WatchEntry

    with pytest.raises(ValidationError):
        WatchEntry(budget_krw=Decimal(budget))


@pytest.mark.asyncio
async def test_watchlist_sum_above_former_cap_is_previewed_not_refused():
    from app.services.strategy_registry import WatchEntry, change_watchlist

    class Total:
        def scalar_one(self):
            return Decimal("4500000")

    class Db:
        async def execute(self, query, params):
            return Total()

    result = await change_watchlist(
        Db(),
        "kr",
        "005930",
        WatchEntry(budget_krw=Decimal("3000000")),
        actor="operator:test",
        reason="preview",
        commit=False,
    )
    assert result["preview"] is True
    assert result["market_total_krw"] == Decimal("4500000")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enabled", "secret", "supplied", "expected"),
    [
        (False, "secret", "secret", 404),
        (True, "", "", 403),
        (True, "secret", "", 401),
        (True, "secret", "wrong", 401),
        (True, "secret", "secret", 200),
        (True, "비밀", "비밀", 200),
    ],
)
async def test_runner_auth_before_db(monkeypatch, enabled, secret, supplied, expected):
    monkeypatch.setattr(settings, "STRATEGY_REGISTRY_READ_ENABLED", enabled)
    monkeypatch.setattr(settings, "STRATEGY_REGISTRY_READ_TOKEN", secret)
    app = FastAPI()
    app.include_router(router)
    app.add_middleware(AuthMiddleware)
    db_calls = []

    class RunnerRead:
        async def execute(self, query, params):
            db_calls.append(params)
            return self

        def mappings(self):
            return self

        def one(self):
            return {
                "watchlist": [{"max_buy_price": "1.00000000000000001"}],
                "strategies": [],
            }

    app.dependency_overrides[get_db] = RunnerRead
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as client:
        response = await client.get(
            PATH,
            params={"market": "us_day"},
            headers=[
                (b"x-strategy-registry-token", supplied.encode("utf-8")),
                (b"cookie", b"session=irrelevant"),
            ],
        )
    assert response.status_code == expected
    if expected == 200:
        assert db_calls == [{"market": "us_day"}]
        assert response.json()["watchlist"][0]["max_buy_price"] == "1.00000000000000001"
    else:
        assert db_calls == []


@pytest.mark.asyncio
async def test_watchlist_commit_refuses_repeatable_read_before_taking_lock():
    from app.services.strategy_registry import WatchEntry, change_watchlist

    class RepeatableRead:
        async def scalar(self, query):
            assert str(query) == "SHOW transaction_isolation"
            return "repeatable read"

    with pytest.raises(ValueError, match="require READ COMMITTED"):
        await change_watchlist(
            RepeatableRead(),
            "kr",
            "005930",
            WatchEntry(),
            actor="operator:test",
            reason="test",
            commit=True,
        )


@pytest.mark.asyncio
async def test_watchlist_cli_sets_read_committed(monkeypatch):
    from scripts import watchlist

    class RecordedEngine(Exception):
        pass

    def create_engine(url, **options):
        assert options.get("isolation_level") == "READ COMMITTED"
        raise RecordedEngine

    monkeypatch.setenv("DATABASE_URL", "postgresql://test@localhost/test")
    monkeypatch.setattr(watchlist, "create_async_engine", create_engine)
    with pytest.raises(RecordedEngine):
        await watchlist.run(watchlist.parser().parse_args(["list", "kr"]))
