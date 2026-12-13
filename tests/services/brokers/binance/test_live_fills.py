import ast
import asyncio
import hashlib
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.services.brokers.binance.live_fills import collector
from app.services.brokers.binance.live_fills.attribution import (
    PilotOrders,
    attribute,
    load_pilot_orders,
)
from app.services.brokers.binance.live_fills.client import Feed, FillClient
from app.services.brokers.binance.live_fills.collector import collect_symbol, parse_fill
from app.services.brokers.binance.usdm_live_pilot.readiness import ReadinessError
from scripts import collect_binance_live_fills as cli

TIME = datetime(2026, 12, 14, tzinfo=UTC)
START = TIME - timedelta(hours=1)
END = TIME + timedelta(hours=1)
ACCOUNT = hashlib.sha256(b"fixture").hexdigest()


def spot_trade(trade_id: int = 3, symbol: str = "BTCUSDT") -> dict:
    return {
        "symbol": symbol,
        "id": trade_id,
        "orderId": 700,
        "orderListId": -1,
        "price": "7819.010000000000000001",
        "qty": "0.002",
        "quoteQty": "15.638020000000000000002",
        "commission": "0.00001",
        "commissionAsset": "BNB",
        "time": collector.milliseconds(TIME),
        "isBuyer": True,
        "isMaker": False,
        "isBestMatch": True,
    }


def futures_trade() -> dict:
    row = spot_trade()
    for name in ("orderListId", "isBestMatch", "isBuyer", "isMaker"):
        del row[name]
    return {
        **row,
        "side": "BUY",
        "positionSide": "BOTH",
        "realizedPnl": "-0.000000000000000000001",
        "buyer": True,
        "maker": False,
    }


def test_signed_get_surface():
    source = Path("app/services/brokers/binance/live_fills/client.py").read_text()
    syntax = ast.parse(source)
    for path in [
        *Path("app/services/brokers/binance/live_fills").glob("*.py"),
        Path("scripts/collect_binance_live_fills.py"),
    ]:
        imports = [
            node
            for node in ast.walk(ast.parse(path.read_text()))
            if isinstance(node, (ast.Import, ast.ImportFrom))
        ]
        assert all("ReadinessClient" not in ast.unparse(node) for node in imports)
    calls = [
        node
        for node in ast.walk(syntax)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in {"request", "build_request"}
    ]
    assert len(calls) == 1
    assert ast.literal_eval(calls[0].args[0]) == "GET"
    assert {feed.value for feed in Feed} == {
        ("api.binance.com", "/api/v3/account"),
        ("api.binance.com", "/api/v3/myTrades"),
        ("fapi.binance.com", "/fapi/v1/userTrades"),
        ("fapi.binance.com", "/fapi/v3/positionRisk"),
        ("fapi.binance.com", "/fapi/v1/income"),
        ("fapi.binance.com", "/fapi/v3/balance"),
    }

    def respond(request):
        assert request.method == "GET"
        assert (request.url.host, request.url.path) in {feed.value for feed in Feed}
        assert request.url.params["signature"]
        assert request.headers["X-MBX-APIKEY"] == "fixture"
        return httpx.Response(200, json=[])

    async def verify():
        api = FillClient("fixture", "fixture", transport=httpx.MockTransport(respond))
        try:
            for feed in Feed:
                await api.get(feed)
            with pytest.raises(ReadinessError, match="unexpected_fill_endpoint"):
                await api.get(("fapi.binance.com", "/fapi/v1/order"))
        finally:
            await api.aclose()

    asyncio.run(verify())


@pytest.mark.parametrize("product", ["spot", "usdm"])
def test_pagination_and_exact_amounts(monkeypatch, product):
    monkeypatch.setattr(collector, "PAGE_SIZE", 2)
    template = spot_trade() if product == "spot" else futures_trade()
    api = Mock()
    api.get = AsyncMock(
        side_effect=[[template, {**template, "id": 5}], [{**template, "id": 7}]]
    )
    rows = asyncio.run(collect_symbol(api, ACCOUNT, product, "BTCUSDT", START, END))
    assert [row.trade_id for row in rows] == [3, 5, 7]
    first, second = api.get.await_args_list
    assert first.kwargs["startTime"] == str(collector.milliseconds(START))
    assert first.kwargs["endTime"] == str(collector.milliseconds(END))
    assert "fromId" not in first.kwargs
    assert second.kwargs["fromId"] == "6"
    assert "startTime" not in second.kwargs
    assert str(rows[0].price) == "7819.010000000000000001"
    assert str(rows[0].quote_qty) == "15.638020000000000000002"
    assert rows[0].trade_time == TIME
    assert len(rows[0].raw_sha256) == 64
    if product == "usdm":
        assert str(rows[0].realized_pnl) == "-1E-21"
        assert rows[0].position_side == "BOTH"


def test_attribution():
    fill = parse_fill(futures_trade(), ACCOUNT, "usdm", "BTCUSDT", TIME)
    p4 = attribute(fill, PilotOrders({700: "p4-fixture"}, False))
    assert (p4.origin, p4.client_order_id) == ("p4", "p4-fixture")
    assert attribute(fill, PilotOrders({}, False)).origin == "manual"
    with pytest.raises(ReadinessError, match="p4_journal_unavailable"):
        attribute(fill, None)
    with pytest.raises(ReadinessError, match="p4_claim_unresolved"):
        attribute(fill, PilotOrders({}, True))


def test_failed_symbol_stages_nothing(monkeypatch, capsys):
    monkeypatch.setattr(collector, "PAGE_SIZE", 1)
    monkeypatch.setattr(collector, "PAGE_CAP", 2)

    async def get(feed, **fields):
        if feed == Feed.SPOT_ACCOUNT:
            return {
                "balances": [
                    {"asset": "BTC", "free": "0", "locked": "1.1"},
                    {"asset": "SOL", "free": "0", "locked": "0"},
                ]
            }
        if fields["symbol"] == "BTCUSDT":
            return [spot_trade(int(fields.get("fromId", "0")))]
        assert fields["symbol"] == "ETHUSDT"
        return [spot_trade(8, "ETHUSDT")] if "startTime" in fields else []

    session = object()

    class Sessions:
        @asynccontextmanager
        async def begin(self):
            yield session

    writer = AsyncMock()
    monkeypatch.setattr(cli, "insert_fills", writer)
    result = asyncio.run(
        cli.collect(
            Mock(get=get), ACCOUNT, ("spot",), {"ETHUSDT"}, START, END, Sessions()
        )
    )
    assert result == 1
    writer.assert_awaited_once()
    assert [fill.symbol for fill in writer.await_args.args[1]] == ["ETHUSDT"]
    assert "BTCUSDT 수집 실패 (trade_page_cap)" in capsys.readouterr().out


def test_gate_precedes_settings_network_and_db(monkeypatch):
    monkeypatch.setenv("BINANCE_LIVE_FILLS_ENABLED", "TRUE")
    blocked = Mock(side_effect=AssertionError("must remain unused"))
    for name in ("PilotSettings", "FillClient", "create_async_engine"):
        monkeypatch.setattr(cli, name, blocked)
    assert cli.main(["--commit"]) == 2
    blocked.assert_not_called()


def test_dry_run_opens_no_db(monkeypatch, capsys):
    monkeypatch.setenv("BINANCE_LIVE_FILLS_ENABLED", "true")
    monkeypatch.setenv("BINANCE_LIVE_API_KEY", "fixture")
    monkeypatch.setenv("BINANCE_LIVE_API_SECRET", "fixture")
    monkeypatch.setenv("BINANCE_USDM_LIVE_PILOT_ACCOUNT_FINGERPRINT", ACCOUNT)
    monkeypatch.setattr(
        cli, "create_async_engine", Mock(side_effect=AssertionError("no DB"))
    )
    monkeypatch.setattr(
        cli, "load_pilot_orders", AsyncMock(side_effect=AssertionError("no DB"))
    )

    def respond(request):
        if request.url.path == "/fapi/v3/balance":
            return httpx.Response(
                200, json=[{"asset": "USDT", "accountAlias": "fixture"}]
            )
        if request.url.path == "/api/v3/account":
            return httpx.Response(200, json={"balances": []})
        assert request.url.path == "/api/v3/myTrades"
        assert request.url.params["symbol"] == "币安人生USDT"
        trade = spot_trade(symbol="币安人生USDT")
        trade["time"] = collector.milliseconds(now - timedelta(seconds=2))
        assert request.url.params["signature"]
        return httpx.Response(200, json=[trade])

    monkeypatch.setattr(
        cli,
        "FillClient",
        lambda key, secret: FillClient(
            key,
            secret,
            transport=httpx.MockTransport(respond),
        ),
    )
    now = datetime.now(UTC)
    since = (now - timedelta(minutes=1)).isoformat()
    assert (
        cli.main(["--product", "spot", "--symbols", "币安人生USDT", "--since", since])
        == 0
    )
    assert "spot 币安人生USDT 체결 1건" in capsys.readouterr().out


def test_existing_and_invalid_spot_candidates(monkeypatch, capsys):
    def respond(request):
        if request.url.path == "/api/v3/account":
            return httpx.Response(
                200,
                json={
                    "balances": [
                        {"asset": asset, "free": "1", "locked": "0"}
                        for asset in ("USDT", "BTC", "币安人生")
                    ]
                },
            )
        symbol = request.url.params["symbol"]
        assert symbol != "USDTBTC"
        if symbol == "币安人生BTC":
            return httpx.Response(400, json={"code": -1121, "msg": "Invalid symbol."})
        return httpx.Response(200, json=[])

    async def collect(explicit):
        api = FillClient("fixture", "fixture", transport=httpx.MockTransport(respond))
        try:
            return await cli.collect(
                api, ACCOUNT, ("spot",), explicit, START, END, None
            )
        finally:
            await api.aclose()

    assert asyncio.run(collect(set())) == 0
    output = capsys.readouterr().out
    assert "spot BTCUSDT 체결 0건" in output
    assert "spot 币安人生USDT 체결 0건" in output
    assert asyncio.run(collect({"币安人生BTC"})) == 1
    assert "币安人生BTC 수집 실패 (bad_symbol)" in capsys.readouterr().out


def test_income_uses_time_ranges_and_splits_full_page(monkeypatch):
    monkeypatch.setattr(collector, "PAGE_SIZE", 2)
    old, new = collector.milliseconds(START), collector.milliseconds(END)
    rows = [
        {"symbol": "BTCUSDT", "time": old, "incomeType": "COMMISSION", "tranId": 1},
        {
            "symbol": "币安人生USDT",
            "time": new,
            "incomeType": "REALIZED_PNL",
            "tranId": 2,
        },
    ]

    async def get(feed, **params):
        assert feed is Feed.USD_INCOME
        assert "page" not in params
        return [
            row
            for row in rows
            if int(params["startTime"]) <= row["time"] <= int(params["endTime"])
        ]

    client = Mock(get=AsyncMock(side_effect=get))
    assert asyncio.run(collector.income_symbols(client, START, END)) == {
        "BTCUSDT",
        "币安人生USDT",
    }
    assert client.get.await_count == 3


def test_usdm_older_backfill_splits_full_date_windows(monkeypatch):
    monkeypatch.setattr(collector, "PAGE_SIZE", 2)
    older = TIME - timedelta(days=14)
    times = (older, older + timedelta(days=3), TIME)
    rows = [
        {**futures_trade(), "id": index, "time": collector.milliseconds(ts)}
        for index, ts in enumerate(times)
    ]

    async def get(feed, **params):
        assert feed is Feed.USD_TRADES
        assert "fromId" not in params
        start, end = int(params["startTime"]), int(params["endTime"])
        assert end - start < 7 * 86_400_000
        return [row for row in rows if start <= row["time"] <= end]

    client = Mock(get=AsyncMock(side_effect=get))
    fills = asyncio.run(collect_symbol(client, ACCOUNT, "usdm", "BTCUSDT", older, END))
    assert [fill.trade_time for fill in fills] == list(times)
    with pytest.raises(ReadinessError, match="outside_retention"):
        asyncio.run(
            collect_symbol(
                client, ACCOUNT, "usdm", "BTCUSDT", TIME - timedelta(days=100), END
            )
        )


def test_unresolved_claim_requires_exchange_evidence_even_if_trade_looks_older():
    fill = parse_fill(futures_trade(), ACCOUNT, "usdm", "BTCUSDT", TIME)
    claim_db_time = TIME + timedelta(milliseconds=400)

    async def execute(query, params):
        assert params == {"fingerprint": ACCOUNT, "symbol": "BTCUSDT"}
        if "claim.created_at" in str(query):
            return [("p4-fixture", None, claim_db_time)]
        return [("p4-fixture", None)]

    @asynccontextmanager
    async def sessions():
        yield Mock(execute=execute)

    pilot = asyncio.run(load_pilot_orders(sessions, ACCOUNT, "BTCUSDT"))
    with pytest.raises(ReadinessError, match="p4_claim_unresolved"):
        attribute(fill, pilot)

    settled = PilotOrders({700: "p4-fixture"}, True)
    assert attribute(fill, settled).client_order_id == "p4-fixture"


def test_unavailable_journal_retries_before_writing(monkeypatch, capsys):
    fill = parse_fill(futures_trade(), ACCOUNT, "usdm", "BTCUSDT", TIME)
    client = Mock(get=AsyncMock(return_value=[]))
    monkeypatch.setattr(cli, "known_symbols", lambda *_: {"BTCUSDT"})
    monkeypatch.setattr(cli, "collect_symbol", AsyncMock(return_value=[fill]))
    journal = AsyncMock(side_effect=[None, PilotOrders({700: "p4-fixture"}, False)])
    monkeypatch.setattr(cli, "load_pilot_orders", journal)
    writer = AsyncMock()
    monkeypatch.setattr(cli, "insert_fills", writer)

    class Sessions:
        @asynccontextmanager
        async def begin(self):
            yield object()

    def run():
        return asyncio.run(
            cli.collect(client, ACCOUNT, ("usdm",), set(), START, END, Sessions())
        )

    assert run() == 1
    assert "p4_journal_unavailable" in capsys.readouterr().out
    writer.assert_not_awaited()
    assert run() == 0
    assert writer.await_args.args[1][0].origin == "p4"


def test_spot_discovery_excludes_reversed_usdt_market():
    balances = {
        "balances": [
            {"asset": asset, "free": "1", "locked": "0"} for asset in ("BTC", "USDT")
        ]
    }
    assert collector.spot_symbols(balances) == {"BTCUSDT"}


def test_discovery_accepts_unicode_identifiers():
    balances = {"balances": [{"asset": "币安人生", "free": "1", "locked": "0"}]}
    assert collector.spot_symbols(balances) == {"币安人生USDT"}


def test_income_rejects_saturated_millisecond(monkeypatch):
    monkeypatch.setattr(collector, "PAGE_SIZE", 2)
    client = Mock(
        get=AsyncMock(
            return_value=[
                {
                    "symbol": "BTCUSDT",
                    "time": collector.milliseconds(TIME),
                    "tranId": 1,
                },
                {"symbol": "", "time": collector.milliseconds(TIME), "tranId": 2},
            ]
        )
    )
    with pytest.raises(ReadinessError, match="income_page_cap"):
        asyncio.run(collector.income_symbols(client, TIME, TIME))
    assert client.get.await_count == 1


@pytest.mark.parametrize("fiat", ["TRY", "MXN"])
def test_spot_discovery_keeps_usdt_as_base_for_held_fiat(fiat):
    balances = {
        "balances": [
            {"asset": asset, "free": "1", "locked": "0"} for asset in ("USDT", fiat)
        ]
    }
    assert "USDT" + fiat in collector.spot_symbols(balances)


def test_sparse_spot_backfill_spans_more_than_100_daily_windows():
    since = START - timedelta(days=101)
    trade = {**spot_trade(), "time": collector.milliseconds(since)}

    async def get(feed, **fields):
        assert feed == Feed.SPOT_TRADES
        if int(fields["startTime"]) <= trade["time"] <= int(fields["endTime"]):
            return [trade]
        return []

    client = Mock(get=AsyncMock(side_effect=get))
    rows = asyncio.run(collect_symbol(client, ACCOUNT, "spot", "BTCUSDT", since, END))
    assert [row.trade_time for row in rows] == [since]
    assert client.get.await_count == 102
