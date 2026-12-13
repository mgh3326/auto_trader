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
from app.services.brokers.binance.live_fills.attribution import PilotOrders, attribute
from app.services.brokers.binance.live_fills.client import Feed, FillClient
from app.services.brokers.binance.live_fills.collector import collect_symbol, parse_fill
from app.services.brokers.binance.usdm_live_pilot.readiness import (
    ReadinessClient,
    ReadinessError,
)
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
    calls = [
        node
        for node in ast.walk(syntax)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "request"
    ]
    assert len(calls) == 1
    assert {kw.arg: ast.unparse(kw.value) for kw in calls[0].keywords} == {
        "host": "host",
        "fields": "fields",
        "signed": "True",
        "confirm": "False",
    }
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
        api = FillClient(
            ReadinessClient(
                "fixture", "fixture", transport=httpx.MockTransport(respond)
            )
        )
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
    assert [call.kwargs["fromId"] for call in api.get.await_args_list] == ["0", "6"]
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
    assert attribute(fill, None).origin == "unknown"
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
            return [spot_trade(int(fields["fromId"]))]
        assert fields["symbol"] == "ETHUSDT"
        return [spot_trade(8, "ETHUSDT")] if fields["fromId"] == "0" else []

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
    for name in ("PilotSettings", "ReadinessClient", "create_async_engine"):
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
        trade = spot_trade()
        trade["time"] = collector.milliseconds(datetime.now(UTC) - timedelta(seconds=1))
        return httpx.Response(200, json=[trade])

    monkeypatch.setattr(
        cli,
        "ReadinessClient",
        lambda key, secret: ReadinessClient(
            key,
            secret,
            transport=httpx.MockTransport(respond),
        ),
    )
    assert cli.main(["--product", "spot", "--symbols", "BTCUSDT"]) == 0
    assert "spot BTCUSDT 체결 1건" in capsys.readouterr().out
