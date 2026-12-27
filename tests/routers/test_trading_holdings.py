import asyncio
import hashlib
from datetime import datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import fakeredis.aioredis
import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from redis.exceptions import ConnectionError

from app.core.config import settings
from app.mcp_server.tooling import portfolio_holdings
from app.middleware import auth
from app.routers import trading_holdings
from app.services import trading_holdings_cache
from app.services.brokers.binance import live_account
from app.services.brokers.binance.live_fills.client import FillClient
from app.services.trading_holdings_cache import TradingHoldingsCache
from app.services.trading_holdings_source import HoldingsKey

PATH = "/trading/api/holdings"
TOKEN = {"X-Retro-Read-Token": "fixture-token"}
REFRESH_TOKEN = {"X-Fixture-Ingest": "refresh-fixture-token"}
KIS = HoldingsKey("kis_live", "kr")
TOSS = HoldingsKey("toss_live", "kr")
MANUAL = HoldingsKey("manual", "kr")
SPOT = ("binance_spot", "crypto")
USDM = ("binance_usdm", "crypto_futures")
pytestmark = pytest.mark.asyncio


@pytest_asyncio.fixture
async def cache():
    async with fakeredis.aioredis.FakeRedis(decode_responses=True) as redis:
        cache = TradingHoldingsCache(redis)
        try:
            yield cache
        finally:
            await asyncio.gather(*cache.background.values())


@pytest.fixture
def sources(monkeypatch):
    kis = SimpleNamespace(
        fetch_my_stocks=AsyncMock(return_value=[]),
        fetch_my_us_stocks=AsyncMock(return_value=[]),
    )
    toss = AsyncMock(return_value=([], [], True))
    manual = AsyncMock(return_value=([], []))
    upbit = AsyncMock(return_value=([], []))
    real_prices = portfolio_holdings._fetch_price_map_for_positions
    real_toss = portfolio_holdings._collect_toss_api_positions
    real_upbit = portfolio_holdings._collect_upbit_positions
    prices = AsyncMock(return_value=({}, [], {}, {}))
    monkeypatch.setattr(portfolio_holdings, "KISClient", lambda **_: kis)
    monkeypatch.setattr(portfolio_holdings, "_collect_toss_api_positions", toss)
    monkeypatch.setattr(portfolio_holdings, "_collect_manual_positions", manual)
    monkeypatch.setattr(portfolio_holdings, "_collect_upbit_positions", upbit)
    monkeypatch.setattr(portfolio_holdings, "_fetch_price_map_for_positions", prices)
    return SimpleNamespace(
        kis=kis,
        toss=toss,
        manual=manual,
        upbit=upbit,
        prices=prices,
        real_prices=real_prices,
        real_toss=real_toss,
        real_upbit=real_upbit,
    )


@pytest_asyncio.fixture
async def client(monkeypatch, cache, sources):
    monkeypatch.setattr(settings, "BINANCE_LIVE_ACCOUNT_READ_ENABLED", False)
    monkeypatch.setattr(settings, "HOLDINGS_READ_ENABLED", True)
    monkeypatch.setattr(settings, "HOLDINGS_REFRESH_ENABLED", True)
    monkeypatch.setattr(settings, "RETRO_API_READ_TOKEN", TOKEN["X-Retro-Read-Token"])
    monkeypatch.setattr(
        settings, "EXECUTION_LEDGER_INGEST_TOKEN_HEADER", "X-Fixture-Ingest"
    )
    monkeypatch.setattr(
        settings, "EXECUTION_LEDGER_INGEST_TOKEN", REFRESH_TOKEN["X-Fixture-Ingest"]
    )
    monkeypatch.setattr(settings, "toss_api_enabled", True)
    monkeypatch.setattr(
        trading_holdings, "get_trading_holdings_cache", AsyncMock(return_value=cache)
    )

    def forbidden():
        pytest.fail("HTTP auth opened a database session")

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
async def test_gate(client, monkeypatch, enabled, configured, method, header, status):
    monkeypatch.setattr(settings, "HOLDINGS_READ_ENABLED", enabled)
    monkeypatch.setattr(settings, "RETRO_API_READ_TOKEN", configured)
    response = await client.request(
        method, PATH, headers={**header, "Cookie": "session_token=fake"}
    )
    assert response.status_code == status
    trading_holdings.get_trading_holdings_cache.assert_not_awaited()


def _account(response, key=KIS):
    assert response.status_code == 200
    return next(
        a for a in response.json()["accounts"] if a["account"] == key.account_mode
    )


def _stock(quantity="1"):
    return {
        "pdno": "005930",
        "prdt_name": "Samsung",
        "hldg_qty": quantity,
        "ord_psbl_qty": "987654321",
        "pchs_avg_pric": "123.456",
        "prpr": "150",
        "evlu_amt": "150",
    }


async def test_cold_kr_calls_only_domestic_toss_and_manual_and_caches_no_sellable(
    client, cache, sources
):
    sources.kis.fetch_my_stocks.return_value = [_stock()]
    response = await client.get(PATH, headers=TOKEN)
    assert response.headers["Cache-Control"] == "no-store"
    assert response.json()["market"] == "kr"
    assert response.json()["cache_age_seconds"] == 0
    assert {a["account"] for a in response.json()["accounts"]} == {
        "kis_live",
        "toss_live",
        "manual",
    }
    account = _account(response)
    assert not account["stale"] and not account["refreshing"]
    assert account["read_at"] == account["verified_at"]
    assert account["positions"] == [
        {
            "symbol": "005930",
            "name": "Samsung",
            "quantity": "1.0",
            "average_cost": "123.456",
            "current_price": "150.0",
            "evaluation_amount": "150.0",
            "profit_loss": "0.0",
            "profit_rate": "0.0",
            "currency": "KRW",
            "price_as_of": None,
        }
    ]
    sources.kis.fetch_my_stocks.assert_awaited_once()
    sources.kis.fetch_my_us_stocks.assert_not_awaited()
    sources.toss.assert_awaited_once_with(
        "equity_kr", need_sellable=False, use_shared_snapshot=False
    )
    sources.manual.assert_awaited_once_with(
        user_id=portfolio_holdings._MCP_USER_ID, market_filter="equity_kr"
    )
    sources.upbit.assert_not_awaited()
    for key in (KIS, TOSS, MANUAL):
        cached = str(await cache.redis.hgetall(key.redis_key))
        assert "sellable" not in cached and "987654321" not in cached

    assert _account(await client.get(PATH, headers=TOKEN)) == account
    sources.kis.fetch_my_stocks.assert_awaited_once()
    sources.toss.assert_awaited_once()
    sources.manual.assert_awaited_once()


class OldClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime.now(tz) - timedelta(minutes=11)


@pytest.mark.parametrize("dirty", [False, True])
async def test_stale_value_returns_before_one_background_refresh(
    client, cache, sources, monkeypatch, dirty
):
    sources.kis.fetch_my_stocks.return_value = [_stock()]
    if not dirty:
        monkeypatch.setattr(trading_holdings_cache, "datetime", OldClock)
    old = _account(await client.get(PATH, headers=TOKEN))
    monkeypatch.setattr(trading_holdings_cache, "datetime", datetime)
    if dirty:
        await cache.mark_dirty(KIS)

    entered, release = asyncio.Event(), asyncio.Event()

    async def broker():
        entered.set()
        await release.wait()
        return [_stock("2")]

    sources.kis.fetch_my_stocks.side_effect = broker
    try:
        async with asyncio.timeout(2):
            first = _account(await client.get(PATH, headers=TOKEN))
            await entered.wait()
            second = _account(await client.get(PATH, headers=TOKEN))
        assert first == second == {**old, "stale": True, "refreshing": True}
        assert sources.kis.fetch_my_stocks.await_count == 2
    finally:
        release.set()
        await asyncio.gather(*cache.background.values())
    state = await cache.get(KIS)
    assert state.snapshot.inventory.positions[0]["quantity"] == "2.0"
    assert state.signal is None


async def test_cold_requests_wait_and_share_redis_single_flight(
    client, cache, sources, monkeypatch
):
    other = TradingHoldingsCache(cache.redis)
    entered, release, follower = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def broker():
        entered.set()
        await release.wait()
        return [_stock()]

    async def observed(key):
        state = await TradingHoldingsCache.get(other, key)
        if key == KIS:
            follower.set()
        return state

    monkeypatch.setattr(other, "get", observed)
    trading_holdings.get_trading_holdings_cache.side_effect = [cache, other]
    sources.kis.fetch_my_stocks.side_effect = broker
    async with asyncio.timeout(2), asyncio.TaskGroup() as group:
        first = group.create_task(client.get(PATH, headers=TOKEN))
        await entered.wait()
        second = group.create_task(client.get(PATH, headers=TOKEN))
        await follower.wait()
        assert not first.done() and not second.done()
        assert sources.kis.fetch_my_stocks.await_count == 1
        release.set()
    assert _account(first.result()) == _account(second.result())
    assert _account(first.result())["positions"][0]["symbol"] == "005930"
    sources.kis.fetch_my_stocks.assert_awaited_once()


@pytest.mark.parametrize(
    ("enabled", "header", "expected"),
    [
        (False, REFRESH_TOKEN, 404),
        (True, TOKEN, 401),
        (True, {"X-Fixture-Ingest": "wrong"}, 401),
    ],
)
async def test_refresh_gate_before_work(client, monkeypatch, enabled, header, expected):
    monkeypatch.setattr(settings, "HOLDINGS_REFRESH_ENABLED", enabled)
    response = await client.post(
        f"{PATH}/refresh",
        content="invalid-json",
        headers={**header, "Cookie": "session_token=fake"},
    )
    assert response.status_code == expected
    trading_holdings.get_trading_holdings_cache.assert_not_awaited()


async def _refresh(client, reason, key=KIS):
    response = await client.post(
        f"{PATH}/refresh",
        headers=REFRESH_TOKEN,
        json={"account_mode": key.account_mode, "market": key.market, "reason": reason},
    )
    assert response.status_code == 200
    return response.json()


async def test_periodic_updates_verified_at_and_logs_one_unsignalled_change(
    client, cache, sources, caplog
):
    sources.kis.fetch_my_stocks.return_value = [_stock()]
    old = _account(await client.get(PATH, headers=TOKEN))
    with caplog.at_level("INFO", logger=trading_holdings_cache.metric_logger.name):
        assert await _refresh(client, "periodic") == {
            "status": "unchanged",
            "read_at": old["read_at"],
        }
        snapshot = (await cache.get(KIS)).snapshot
        assert snapshot.verified_at > old["verified_at"]
        assert snapshot.read_at == old["read_at"]
        sources.kis.fetch_my_stocks.return_value = [_stock("2")]
        changed = await _refresh(client, "periodic")
        assert changed["status"] == "replaced"
        assert changed["read_at"] > old["read_at"]
        assert (
            _account(await client.get(PATH, headers=TOKEN))["positions"][0]["quantity"]
            == "2.0"
        )
    assert [
        r.message
        for r in caplog.records
        if r.name == trading_holdings_cache.metric_logger.name
    ] == [
        "holdings_unsignalled_change count=1 account_mode=kis_live market=kr symbols=005930"
    ]


async def test_periodic_after_signal_does_not_log_unsignalled_change(
    client, cache, sources, caplog
):
    await client.get(PATH, headers=TOKEN)
    await cache.mark_dirty(KIS)
    sources.kis.fetch_my_stocks.return_value = [_stock()]
    with caplog.at_level("INFO", logger=trading_holdings_cache.metric_logger.name):
        assert (await _refresh(client, "periodic"))["status"] == "replaced"
    assert "holdings_unsignalled_change" not in caplog.text
    assert (await cache.get(KIS)).signal is None


async def test_order_event_refreshes_only_target_key(client, cache, sources):
    await client.get(PATH, headers=TOKEN)
    old = (await cache.get(KIS)).snapshot
    sources.kis.fetch_my_stocks.return_value = [_stock()]
    result = await _refresh(client, "order_event")
    assert result["status"] == "refreshed"
    assert result["read_at"] > old.read_at
    assert sources.kis.fetch_my_stocks.await_count == 2
    sources.toss.assert_awaited_once()
    sources.manual.assert_awaited_once()


async def test_signal_during_read_survives_publication(client, cache, sources):
    async def broker():
        await cache.mark_dirty(KIS)
        return [_stock()]

    sources.kis.fetch_my_stocks.side_effect = broker
    assert (await _refresh(client, "order_event"))["status"] == "refreshed"
    assert (await cache.get(KIS)).signal is not None
    sources.kis.fetch_my_stocks.side_effect = None
    assert (await _refresh(client, "order_event"))["status"] == "refreshed"
    assert (await cache.get(KIS)).signal is None


async def test_errors_are_redacted_and_failed_inventory_is_not_cached(
    client, cache, sources
):
    sources.toss.side_effect = [
        ([], [{"error": "credential-fixture"}], False),
        ([], [], True),
    ]
    failed = await client.get(PATH, headers=TOKEN)
    assert "credential-fixture" not in failed.text
    assert _account(failed, TOSS)["error_class"] == "read_failed"
    assert (await cache.get(TOSS)).snapshot is None
    assert _account(await client.get(PATH, headers=TOKEN), TOSS)["status"] == "ok"
    assert sources.toss.await_count == 2


async def test_http_keeps_small_and_unpriced_positions(client, sources):
    sources.manual.return_value = (
        [
            {
                "symbol": "005930",
                "instrument_type": "equity_kr",
                "quantity": Decimal("0.000001000000000001"),
                "broker_sellable_quantity": 999,
                "account": "secret-account",
                "api_key": "credential-fixture",
            }
        ],
        [],
    )
    response = await client.get(PATH, headers=TOKEN)
    position = _account(response, MANUAL)["positions"][0]
    assert position["quantity"] == "0.000001000000000001"
    assert position["current_price"] is None
    for private in ("secret-account", "credential-fixture", "sellable"):
        assert private not in response.text


async def test_crypto_route_uses_read_only_price_enrichment(
    client, sources, monkeypatch
):
    from app.core import db
    from app.mcp_server.tooling import market_data_indicators

    monkeypatch.setattr(
        db, "AsyncSessionLocal", lambda: pytest.fail("crypto route opened a DB session")
    )
    candles = AsyncMock(
        side_effect=AssertionError("crypto route queried candle fallback")
    )
    monkeypatch.setattr(market_data_indicators.upbit_service, "fetch_ohlcv", candles)
    monkeypatch.setattr(
        portfolio_holdings,
        "get_active_upbit_markets",
        AsyncMock(return_value={"KRW-BTC"}),
    )
    monkeypatch.setattr(
        portfolio_holdings.upbit_service,
        "fetch_multiple_current_prices",
        AsyncMock(return_value={"KRW-BTC": 10000}),
    )
    # Exercise the real price helper for this test.
    sources.prices.side_effect = sources.real_prices
    sources.upbit.return_value = (
        [
            {
                "symbol": "KRW-BTC",
                "instrument_type": "crypto",
                "quantity": 1,
                "avg_buy_price": 9000,
            }
        ],
        [],
    )
    response = await client.get(PATH, params={"market": "crypto"}, headers=TOKEN)
    assert (
        _account(response, HoldingsKey("upbit", "crypto"))["positions"][0][
            "current_price"
        ]
        == "10000.0"
    )
    candles.assert_not_awaited()
    sources.kis.fetch_my_stocks.assert_not_awaited()
    sources.kis.fetch_my_us_stocks.assert_not_awaited()
    sources.toss.assert_not_awaited()
    sources.manual.assert_awaited_once_with(
        user_id=portfolio_holdings._MCP_USER_ID, market_filter="crypto"
    )


async def test_missing_key_times_out_without_overwriting_other_accounts(
    client, cache, sources, monkeypatch
):
    monkeypatch.setattr(trading_holdings, "WAIT_SECONDS", 0.1)
    entered = asyncio.Event()

    async def broker():
        entered.set()
        await asyncio.Event().wait()

    sources.kis.fetch_my_stocks.side_effect = broker
    async with asyncio.timeout(2):
        response = await client.get(PATH, headers=TOKEN)
    assert entered.is_set()
    assert _account(response) == {
        "account": "kis_live",
        "status": "error",
        "error_class": "read_failed",
        "positions": [],
        "read_at": None,
        "verified_at": None,
        "refreshing": False,
        "stale": True,
    }
    assert _account(response, MANUAL)["status"] == "ok"
    assert (await cache.get(KIS)).snapshot is None


async def test_manual_toss_is_shadowed_at_response_time(client, cache, sources):
    row = {"symbol": "005930", "instrument_type": "equity_kr", "quantity": 1}
    sources.toss.return_value = ([{**row, "broker": "toss"}], [], True)
    sources.manual.return_value = (
        [{**row, "broker": "toss"}, {**row, "broker": "kis"}],
        [],
    )
    response = await client.get(PATH, headers=TOKEN)
    assert len(_account(response, MANUAL)["positions"]) == 1
    assert len((await cache.get(MANUAL)).snapshot.inventory.positions) == 2
    sources.toss.return_value = ([], [], True)
    assert (await _refresh(client, "order_event", TOSS))["status"] == "refreshed"
    assert (
        len(_account(await client.get(PATH, headers=TOKEN), MANUAL)["positions"]) == 2
    )
    sources.manual.assert_awaited_once()


async def test_manual_crypto_inventory_remains_visible_without_redis_key(
    client, cache, sources
):
    sources.manual.return_value = (
        [{"symbol": "KRW-ETH", "instrument_type": "crypto", "quantity": 1}],
        [],
    )
    response = await client.get(PATH, params={"market": "crypto"}, headers=TOKEN)
    key = HoldingsKey("manual", "crypto")
    assert _account(response, key)["positions"][0]["symbol"] == "KRW-ETH"
    assert (await cache.get(key)).snapshot is None
    sources.manual.assert_awaited_once_with(
        user_id=portfolio_holdings._MCP_USER_ID, market_filter="crypto"
    )
    sources.kis.fetch_my_stocks.assert_not_awaited()
    sources.toss.assert_not_awaited()


async def test_toss_cache_isolated_by_configured_account(
    client, cache, sources, monkeypatch
):
    row = {"symbol": "005930", "instrument_type": "equity_kr", "quantity": 1}
    monkeypatch.setattr(settings, "toss_api_account_seq", 10000001)
    first = HoldingsKey("toss_live", "kr")
    sources.toss.return_value = ([row], [], True)
    assert (
        _account(await client.get(PATH, headers=TOKEN), first)["positions"][0][
            "quantity"
        ]
        == "1"
    )
    await cache.mark_dirty(first)

    monkeypatch.setattr(settings, "toss_api_account_seq", 10000002)
    second = HoldingsKey("toss_live", "kr")
    assert first.redis_key != second.redis_key
    assert "10000001" not in first.redis_key and "10000002" not in second.redis_key
    assert (await cache.get(second)).signal is None
    sources.toss.return_value = ([{**row, "quantity": 2}], [], True)
    assert (
        _account(await client.get(PATH, headers=TOKEN), second)["positions"][0][
            "quantity"
        ]
        == "2"
    )
    assert (await cache.get(first)).snapshot.inventory.positions[0]["quantity"] == "1"
    assert (await cache.get(first)).signal is not None


async def test_toss_event_bypasses_a_warm_inner_snapshot(
    client, cache, sources, monkeypatch
):
    from app.services import toss_portfolio_service, toss_portfolio_snapshot_cache
    from app.services.brokers.toss.dto import TossHoldings
    from tests.test_toss_portfolio_service import _holding

    broker = SimpleNamespace(
        holdings=AsyncMock(
            side_effect=[
                TossHoldings(
                    items=[
                        _holding(
                            symbol="005930",
                            market_country="KR",
                            currency="KRW",
                            quantity="1",
                        )
                    ]
                ),
                TossHoldings(
                    items=[
                        _holding(
                            symbol="005930",
                            market_country="KR",
                            currency="KRW",
                            quantity="2",
                        )
                    ]
                ),
            ]
        ),
        aclose=AsyncMock(),
        sellable_quantity=AsyncMock(),
        buying_power=AsyncMock(),
    )
    monkeypatch.setattr(
        toss_portfolio_service.TossReadClient, "from_settings", lambda: broker
    )
    inner_cache = toss_portfolio_snapshot_cache.TossPortfolioSnapshotCache(
        redis_client=cache.redis, ttl_seconds=60
    )
    monkeypatch.setattr(
        toss_portfolio_snapshot_cache,
        "get_shared_portfolio_snapshot_cache",
        lambda: inner_cache,
    )
    await toss_portfolio_service.fetch_toss_portfolio_snapshot(need_cash=False)
    sources.toss.side_effect = sources.real_toss
    assert (await _refresh(client, "order_event", TOSS))["status"] == "refreshed"
    assert (
        _account(await client.get(PATH, headers=TOKEN), TOSS)["positions"][0][
            "quantity"
        ]
        == "2.0"
    )
    assert broker.holdings.await_count == 2
    broker.sellable_quantity.assert_not_awaited()
    broker.buying_power.assert_not_awaited()


@pytest.mark.parametrize("initialize", [False, True])
async def test_redis_outage_reads_market_sources_once_for_overlapping_requests(
    client, cache, sources, monkeypatch, initialize
):
    failure = AsyncMock(side_effect=ConnectionError("fixture Redis outage"))
    if initialize:
        monkeypatch.setattr(trading_holdings, "get_trading_holdings_cache", failure)
    else:
        monkeypatch.setattr(cache.redis, "hgetall", failure)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def broker():
        entered.set()
        await release.wait()
        return [_stock()]

    original = getattr(trading_holdings_cache, "read_uncached_holdings", None)
    joined = asyncio.Event()
    attempts = 0
    if original is not None:

        async def read(key):
            nonlocal attempts
            if key == KIS:
                attempts += 1
                if attempts == 2:
                    joined.set()
            return await original(key)

        monkeypatch.setattr(trading_holdings, "read_uncached_holdings", read)
    sources.kis.fetch_my_stocks.side_effect = broker
    try:
        async with asyncio.timeout(1), asyncio.TaskGroup() as tasks:
            first = tasks.create_task(client.get(PATH, headers=TOKEN))
            await entered.wait()
            second = tasks.create_task(client.get(PATH, headers=TOKEN))
            await joined.wait()
            release.set()
    finally:
        release.set()
    for task in (first, second):
        response = task.result()
        assert _account(response)["positions"][0]["symbol"] == "005930"
        assert response.json()["cache_age_seconds"] is None
    sources.kis.fetch_my_stocks.assert_awaited_once()
    sources.kis.fetch_my_us_stocks.assert_not_awaited()
    sources.upbit.assert_not_awaited()


async def test_upbit_keeps_delisted_balance(client, sources, monkeypatch):
    from app.services.upbit_symbol_universe_service import UpbitSymbolInactiveError

    sources.upbit.side_effect = sources.real_upbit
    monkeypatch.setattr(
        portfolio_holdings.upbit_service,
        "fetch_my_coins",
        AsyncMock(
            return_value=[{"currency": "DELISTED", "balance": "2", "locked": "1"}]
        ),
    )
    monkeypatch.setattr(
        portfolio_holdings,
        "get_upbit_korean_name_by_coin",
        AsyncMock(side_effect=UpbitSymbolInactiveError("fixture inactive")),
    )
    response = await client.get(PATH, params={"market": "crypto"}, headers=TOKEN)
    position = _account(response, HoldingsKey("upbit", "crypto"))["positions"][0]
    assert (position["symbol"], position["quantity"], position["current_price"]) == (
        "KRW-DELISTED",
        "3.0",
        None,
    )


@pytest.mark.parametrize("initialize", [True, False])
async def test_slow_redis_falls_back_to_source(
    client, cache, sources, monkeypatch, initialize
):
    monkeypatch.setattr(trading_holdings, "CACHE_READ_SECONDS", 0.05)
    monkeypatch.setattr(trading_holdings, "WAIT_SECONDS", 0.5)

    async def hang(*args):
        await asyncio.Event().wait()

    if initialize:
        monkeypatch.setattr(trading_holdings, "get_trading_holdings_cache", hang)
    else:
        monkeypatch.setattr(cache.redis, "hgetall", hang)
    sources.kis.fetch_my_stocks.return_value = [_stock()]
    async with asyncio.timeout(1):
        response = await client.get(PATH, headers=TOKEN)
    account = _account(response)
    assert account["status"] == "ok"
    assert not account["stale"]
    assert account["positions"][0]["symbol"] == "005930"
    sources.kis.fetch_my_stocks.assert_awaited_once()


@pytest.mark.parametrize("hang", [False, True])
async def test_failed_signal_check_keeps_published_snapshot_stale(
    client, cache, sources, monkeypatch, hang
):
    monkeypatch.setattr(trading_holdings, "CACHE_READ_SECONDS", 0.05)
    original = cache.get

    async def broker():
        await cache.mark_dirty(KIS)

        async def fail_signal_check(key):
            if key == KIS:
                if hang:
                    await asyncio.Event().wait()
                raise ConnectionError("fixture outage")
            return await original(key)

        monkeypatch.setattr(cache, "get", fail_signal_check)
        return [_stock("2")]

    sources.kis.fetch_my_stocks.side_effect = broker
    async with asyncio.timeout(1):
        response = await client.get(PATH, headers=TOKEN)
    account = _account(response)
    assert account["status"] == "ok"
    assert account["stale"]
    state = await original(KIS)
    assert state.signal
    assert account["positions"] == state.snapshot.inventory.positions
    assert account["positions"][0]["quantity"] == "2.0"
    sources.kis.fetch_my_stocks.assert_awaited_once()


@pytest.mark.parametrize("market", ["kr", "us"])
async def test_invalid_toss_namespace_is_account_local(
    client, sources, monkeypatch, caplog, market
):
    invalid = "malformed-fixture-fingerprint"
    monkeypatch.setattr(settings, "toss_api_client_id", None)
    monkeypatch.setattr(settings, "toss_token_namespace_fp", invalid)
    response = await client.get(PATH, headers=TOKEN, params={"market": market})
    assert _account(response)["status"] == _account(response, MANUAL)["status"] == "ok"
    toss = _account(response, TOSS)
    assert toss["status"] == "error"
    assert toss["error_class"] == "configuration_unavailable"
    assert toss["positions"] == []
    refresh = await client.post(
        f"{PATH}/refresh",
        headers=REFRESH_TOKEN,
        json={"account_mode": "toss_live", "market": market, "reason": "periodic"},
    )
    assert refresh.status_code == 200
    assert refresh.json() == {
        "status": "error",
        "read_at": None,
        "error_class": "configuration_unavailable",
    }
    assert invalid not in response.text
    assert invalid not in refresh.text
    assert invalid not in caplog.text
    sources.toss.assert_not_awaited()


async def test_upbit_universe_failure_retains_manual_quantity(
    client, sources, monkeypatch
):
    from app.services.upbit_symbol_universe_service import UpbitSymbolUniverseEmptyError

    row = {"symbol": "KRW-BTC", "instrument_type": "crypto", "quantity": "1.25"}
    sources.manual.return_value = ([row], [])
    sources.prices.side_effect = sources.real_prices
    monkeypatch.setattr(
        portfolio_holdings,
        "get_active_upbit_markets",
        AsyncMock(side_effect=UpbitSymbolUniverseEmptyError("empty universe")),
    )
    response = await client.get(PATH, params={"market": "crypto"}, headers=TOKEN)
    account = _account(response, MANUAL)
    assert account["error_class"] == "price_unavailable"
    assert account["positions"][0]["quantity"] == "1.25"
    with pytest.raises(UpbitSymbolUniverseEmptyError):
        await sources.real_prices([row])


async def test_missing_average_cost_remains_null(client, sources):
    stock = _stock()
    stock.pop("pchs_avg_pric")
    sources.kis.fetch_my_stocks.return_value = [stock]
    response = await client.get(PATH, headers=TOKEN)
    assert _account(response)["positions"][0]["average_cost"] is None


async def test_periodic_quote_only_change_updates_quote_without_inventory_signal(
    client, sources, caplog
):
    sources.kis.fetch_my_stocks.return_value = [_stock()]
    original = _account(await client.get(PATH, headers=TOKEN))
    sources.kis.fetch_my_stocks.return_value = [
        {**_stock(), "prpr": "160", "evlu_amt": "160"}
    ]
    with caplog.at_level("INFO", logger=trading_holdings_cache.metric_logger.name):
        result = await _refresh(client, "periodic")
    assert result == {"status": "unchanged", "read_at": original["read_at"]}
    assert "holdings_unsignalled_change" not in caplog.text
    assert (
        _account(await client.get(PATH, headers=TOKEN))["positions"][0]["current_price"]
        == "160.0"
    )


async def test_periodic_coalesced_with_stale_get_compares_inventory(
    client, cache, sources, monkeypatch
):
    sources.kis.fetch_my_stocks.return_value = [_stock()]
    monkeypatch.setattr(trading_holdings_cache, "datetime", OldClock)
    await client.get(PATH, headers=TOKEN)
    monkeypatch.setattr(trading_holdings_cache, "datetime", datetime)
    entered, joined, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def broker():
        entered.set()
        await release.wait()
        return [_stock()]

    original = cache.refresh

    async def refresh(key, observed, *, periodic=False):
        if key == KIS and periodic:
            joined.set()
        return await original(key, observed, periodic=periodic)

    monkeypatch.setattr(cache, "refresh", refresh)
    sources.kis.fetch_my_stocks.side_effect = broker
    try:
        assert _account(await client.get(PATH, headers=TOKEN))["refreshing"]
        async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
            await entered.wait()
            periodic = tasks.create_task(_refresh(client, "periodic"))
            await joined.wait()
            release.set()
    finally:
        release.set()
    assert periodic.result()["status"] == "unchanged"
    assert sources.kis.fetch_my_stocks.await_count == 2


@pytest.mark.parametrize("signal", [None, "before", "during"])
async def test_shared_refresh_logs_only_unsignalled_inventory_change(
    client, cache, sources, monkeypatch, caplog, signal
):
    sources.kis.fetch_my_stocks.return_value = [_stock()]
    monkeypatch.setattr(trading_holdings_cache, "datetime", OldClock)
    await client.get(PATH, headers=TOKEN)
    monkeypatch.setattr(trading_holdings_cache, "datetime", datetime)
    if signal == "before":
        await cache.mark_dirty(KIS)
    entered, joined, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    original = cache.refresh

    async def broker():
        entered.set()
        await release.wait()
        return [_stock("2")]

    async def refresh(key, observed, *, periodic=False):
        if key == KIS and periodic:
            joined.set()
        return await original(key, observed, periodic=periodic)

    monkeypatch.setattr(cache, "refresh", refresh)
    sources.kis.fetch_my_stocks.side_effect = broker
    caplog.set_level("INFO", logger=trading_holdings_cache.metric_logger.name)
    try:
        assert _account(await client.get(PATH, headers=TOKEN))["refreshing"]
        async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
            await entered.wait()
            periodic = tasks.create_task(_refresh(client, "periodic"))
            await joined.wait()
            if signal == "during":
                await cache.mark_dirty(KIS)
            release.set()
    finally:
        release.set()
    assert periodic.result()["status"] == (
        "unchanged" if signal == "during" else "replaced"
    )
    assert caplog.messages.count(
        "holdings_unsignalled_change count=1 account_mode=kis_live market=kr symbols=005930"
    ) == (1 if signal is None else 0)


async def test_disabled_toss_refresh_neither_dirties_nor_publishes(
    client, cache, sources, monkeypatch
):
    monkeypatch.setattr(settings, "toss_api_enabled", False)
    assert await _refresh(client, "order_event", TOSS) == {
        "status": "error",
        "read_at": None,
    }
    assert not await cache.redis.exists(TOSS.redis_key)
    sources.toss.assert_not_awaited()


@pytest.fixture
def binance(client, monkeypatch):
    monkeypatch.setattr(settings, "BINANCE_LIVE_ACCOUNT_READ_ENABLED", True)
    monkeypatch.setenv(live_account.KEY_ENV, "FixtureKey")
    monkeypatch.setenv(live_account.SECRET_ENV, "FixtureSecret")
    fingerprint = hashlib.sha256(b"fixture-alias").hexdigest()
    monkeypatch.setenv(live_account.FINGERPRINT_ENV, fingerprint)

    def no_journal(*args):
        pytest.fail("Holdings read reached the P4 journal")

    monkeypatch.setattr(live_account, "_p4_events", no_journal)
    position = {
        "symbol": "BTCUSDT",
        "positionSide": "SHORT",
        "positionAmt": "-0.00100000",
        "entryPrice": "90000.010000000000000001",
        "markPrice": "90100.00",
        "unRealizedProfit": "-0.09999999",
        "updateTime": 1766110500000,
    }
    bodies = {
        "/fapi/v3/balance": [{"asset": "USDT", "accountAlias": "fixture-alias"}],
        "/api/v3/account": {
            "accountType": "SPOT",
            "updateTime": 1766110500010,
            "balances": [
                {
                    "asset": "BTC",
                    "free": "10000000000000000000000000000",
                    "locked": "0.000000000000000001",
                },
                {"asset": "ETH", "free": "0.0", "locked": "0.0"},
                {"asset": "USDT", "free": "10", "locked": "0"},
            ],
        },
        "/fapi/v3/positionRisk": [
            position,
            {
                **position,
                "positionSide": "LONG",
                "positionAmt": "0.25",
                "markPrice": None,
            },
            {"positionAmt": "0.0"},
        ],
    }
    seen = []

    def respond(request):
        path = request.url.path
        assert request.method == "GET"
        # Fail if holdings reaches any order, listenKey, or enrichment endpoint.
        assert path in bodies
        seen.append(path)
        return httpx.Response(200, json=bodies[path])

    def make_client(key, secret):
        return FillClient(key, secret, transport=httpx.MockTransport(respond))

    monkeypatch.setattr(live_account, "FillClient", make_client)
    return seen


async def test_crypto_cold_read_calls_only_spot_and_upbit_brokers(
    client, sources, binance
):
    response = await client.get(PATH, params={"market": "crypto"}, headers=TOKEN)
    assert _account(response, HoldingsKey(*SPOT))["positions"] == [
        {
            "symbol": "BTC",
            "name": None,
            "quantity": "10000000000000000000000000000.000000000000000001",
            "average_cost": None,
            "current_price": None,
            "evaluation_amount": None,
            "profit_loss": None,
            "profit_rate": None,
            "currency": "BTC",
            "price_as_of": None,
        }
    ]
    assert binance == ["/fapi/v3/balance", "/api/v3/account"]
    sources.upbit.assert_awaited_once_with("crypto", include_inactive=True)
    sources.kis.fetch_my_stocks.assert_not_awaited()
    sources.kis.fetch_my_us_stocks.assert_not_awaited()
    sources.toss.assert_not_awaited()


async def test_crypto_futures_cold_read_calls_only_usdm(client, sources, binance):
    response = await client.get(
        PATH, params={"market": "crypto_futures"}, headers=TOKEN
    )
    assert response.status_code == 200
    assert [account["account"] for account in response.json()["accounts"]] == [
        "binance_usdm"
    ]
    positions = _account(response, HoldingsKey(*USDM))["positions"]
    assert positions == [
        {
            "symbol": "BTCUSDT",
            "name": None,
            "side": side,
            "quantity": amount,
            "average_cost": "90000.010000000000000001",
            "current_price": mark,
            "evaluation_amount": None,
            "profit_loss": "-0.09999999",
            "profit_rate": None,
            "currency": "USDT",
            "price_as_of": None,
        }
        for side, amount, mark in (
            ("long", "0.25", None),
            ("short", "-0.00100000", "90100.00"),
        )
    ]
    assert binance == ["/fapi/v3/balance", "/fapi/v3/positionRisk"]
    for reader in (
        sources.kis.fetch_my_stocks,
        sources.kis.fetch_my_us_stocks,
        sources.upbit,
        sources.toss,
        sources.manual,
        sources.prices,
    ):
        reader.assert_not_awaited()


@pytest.mark.parametrize(
    ("target", "other", "endpoint"),
    [
        (SPOT, USDM, "/api/v3/account"),
        (USDM, SPOT, "/fapi/v3/positionRisk"),
    ],
)
async def test_binance_refresh_reads_only_target_key(
    client, cache, sources, binance, target, other, endpoint
):
    key = HoldingsKey(*target)
    assert (await _refresh(client, "fill", key))["status"] == "refreshed"
    snapshot = (await cache.get(key)).snapshot
    assert snapshot is not None and snapshot.inventory.positions
    assert (await cache.get(HoldingsKey(*other))).snapshot is None
    assert binance == ["/fapi/v3/balance", endpoint]
    sources.upbit.assert_not_awaited()
    sources.manual.assert_not_awaited()


async def test_unconfigured_binance_only_errors_its_account(
    client, cache, binance, monkeypatch
):
    assert (await _refresh(client, "fill", HoldingsKey(*SPOT)))["status"] == "refreshed"
    binance.clear()
    monkeypatch.delenv(live_account.SECRET_ENV)
    response = await client.get(PATH, params={"market": "crypto"}, headers=TOKEN)
    spot = _account(response, HoldingsKey(*SPOT))
    assert (spot["status"], spot["error_class"], spot["positions"]) == (
        "error",
        "configuration_unavailable",
        [],
    )
    assert _account(response, HoldingsKey("upbit", "crypto"))["status"] == "ok"
    assert _account(response, HoldingsKey("manual", "crypto"))["status"] == "ok"
    assert (await cache.get(HoldingsKey(*SPOT))).snapshot is None
    assert binance == []
