"""Exercise the actual signed adapter and send fence against a fake HTTP venue."""

from contextlib import asynccontextmanager
from decimal import Decimal as D
from types import SimpleNamespace

import httpx
import numpy as np
import pytest
import pytest_asyncio

from app.services.brokers.binance.spot_demo.execution_client import (
    BinanceSpotDemoExecutionClient,
)
from app.services.brokers.binance.spot_demo.zone_ladder import (
    MarketData,
    Orders,
    Unresolved,
)
from app.services.zone_ladder_mock.core import (
    HOUR,
    LIFE,
    MINUTE,
    Bar,
    Zone,
    detect_latest,
)
from app.services.zone_ladder_mock.journal import Episode
from app.services.zone_ladder_mock.runner import Runner
from research.order_block.sim import simulate

FORMED = 200 * HOUR
ZONE = Zone(
    symbol="BTCUSDT",
    arm="ob",
    formed=FORMED,
    sign=1,
    top=D(100),
    mid=D(96),
    bottom=D(92),
    stop=D(88),
    t1=D(110),
)
RULES = {
    "symbol": "BTCUSDT",
    "status": "TRADING",
    "isSpotTradingAllowed": True,
    "baseAsset": "BTC",
    "quoteAsset": "USDT",
    "orderTypes": ["LIMIT"],
    "filters": [
        {
            "filterType": "LOT_SIZE",
            "stepSize": "0.001",
            "minQty": "0.001",
            "maxQty": "100",
        },
        {
            "filterType": "PRICE_FILTER",
            "tickSize": "0.01",
            "minPrice": "0.01",
            "maxPrice": "10000",
        },
        {"filterType": "MIN_NOTIONAL", "minNotional": "5"},
    ],
}


class MemoryJournal:
    def __init__(self):
        self.rows = {}

    async def list(self, account_ref, *, since=None):
        return [Episode.model_validate(state) for state in self.rows.values()]

    async def save(self, account_ref, episode):
        self.rows[episode.zone.key] = episode.model_dump(mode="json")


class MemoryRecorder:
    def __init__(self):
        self.rows = {}

    @asynccontextmanager
    async def account_lock(self, **kwargs):
        yield

    async def get(self, cid, *, read_only):
        return self.rows.get(cid)

    async def record(self, intent):
        previous = self.rows.get(intent.client_order_id)
        if previous and (
            previous.qty != intent.qty or previous.meta["leg"] != intent.meta["leg"]
        ):
            raise ValueError("client_order_id intent conflict")
        return self.rows.setdefault(
            intent.client_order_id,
            SimpleNamespace(
                status="planned",
                qty=intent.qty,
                meta=dict(intent.meta),
                broker_order_id=None,
            ),
        )

    async def claim(self, cid, *, entry_dispatch=None):
        row = self.rows[cid]
        if row.status == "planned":
            row.status = "sending"
            row.meta.update(entry_dispatch or {})
            return True
        return False

    async def confirm_binance_spot_absence(self, cid, *, account_ref):
        row = self.rows[cid]
        assert row.status in ("sending", "uncertain") and row.broker_order_id is None
        row.status = "rejected"
        row.meta["no_order_proven"] = True
        return row

    async def update(self, cid, *, status, meta=None, broker_order_id=None):
        row = self.rows[cid]
        row.status = status
        row.meta.update(meta or {})
        row.broker_order_id = broker_order_id or row.broker_order_id


class FakeExchange:
    def __init__(self, recorder):
        self.recorder = recorder
        self.orders = {}
        self.fills = {}
        self.posts = []
        self.cancels = []
        self.feed = {}
        self.free_btc = "20"
        self.free_usdt = "10000"
        self.free_bnb = "0"
        self.locked_bnb = "0"
        self.reject_post = False
        self.fail_post = False
        self.fail_cancel = False
        self.bid = "100"
        self.found = True
        self.now = FORMED
        self.hidden = set()
        self.symbol_trades = []

    def reply(self, request):
        assert request.url.host == "demo-api.binance.com"
        q = request.url.params
        method, path = request.method, request.url.path
        if path.endswith("/exchangeInfo"):
            symbol = q["symbol"]
            return httpx.Response(
                200,
                json={
                    "symbols": [
                        {
                            **RULES,
                            "symbol": symbol,
                            "baseAsset": symbol.removesuffix("USDT"),
                        }
                    ]
                },
            )
        if path.endswith("/ticker/bookTicker"):
            return httpx.Response(
                200, json={"symbol": q["symbol"], "bidPrice": self.bid}
            )
        if path.endswith("/klines"):
            step = MINUTE if q["interval"] == "1m" else HOUR
            start, end = int(q["startTime"]) // 1000, int(q["endTime"]) // 1000 + 1
            return httpx.Response(
                200,
                json=[
                    [
                        stamp * 1000,
                        *map(str, (b.open, b.high, b.low, b.close)),
                        "0",
                        (stamp + step) * 1000 - 1,
                    ]
                    for stamp in range(start, end, step)
                    if (b := self.feed.get((step, stamp))) is not None
                ],
            )
        if path.endswith("/account"):
            return httpx.Response(
                200,
                json={
                    "balances": [
                        {"asset": "USDT", "free": self.free_usdt, "locked": "0"},
                        {"asset": "BTC", "free": self.free_btc, "locked": "0"},
                        {
                            "asset": "BNB",
                            "free": self.free_bnb,
                            "locked": self.locked_bnb,
                        },
                    ]
                },
            )
        if path.endswith("/myTrades"):
            return httpx.Response(
                200,
                json=self.fills.get(q["orderId"], [])
                if "orderId" in q
                else self.symbol_trades,
            )
        assert path.endswith("/order")
        if method == "POST":
            cid = q["newClientOrderId"]
            assert self.recorder.rows[cid].status == "sending"
            assert cid not in self.orders
            if self.reject_post:
                return httpx.Response(
                    400, json={"code": -1013, "msg": "Filter failure: LOT_SIZE"}
                )
            row = {
                "orderId": len(self.orders) + 1,
                "clientOrderId": cid,
                "type": q["type"],
                "symbol": q["symbol"],
                "side": q["side"],
                "price": q["price"],
                "origQty": q["quantity"],
                "timeInForce": q["timeInForce"],
                "status": "NEW",
                "executedQty": "0",
                "cummulativeQuoteQty": "0",
            }
            self.orders[cid] = row
            self.posts.append(row)
            if self.fail_post:
                raise httpx.ReadTimeout("response lost", request=request)
            return httpx.Response(200, json=row)
        row = (
            next(r for r in self.posts if str(r["orderId"]) == q["orderId"])
            if "orderId" in q
            else self.orders.get(q.get("origClientOrderId"))
        )
        if row is None or not self.found or row["orderId"] in self.hidden:
            return httpx.Response(400, json={"code": -2013})
        if method == "DELETE":
            if self.fail_cancel:
                raise httpx.ReadTimeout("cancel response lost", request=request)
            self.cancels.append(row["clientOrderId"])
            row.update(status="CANCELED", clientOrderId="venue-cancel-id")
        return httpx.Response(200, json=row)

    def fill(self, index, qty, price, minute, *, commission="0", asset="USDT"):
        row = self.posts[index]
        order_id = row["orderId"]
        fills = self.fills.setdefault(str(order_id), [])
        fills.append(
            {
                "id": len(fills) + 1,
                "orderId": order_id,
                "symbol": row["symbol"],
                "qty": str(qty),
                "price": str(price),
                "time": minute * 1000 + 1,
                "commission": commission,
                "commissionAsset": asset,
                "isBuyer": row["side"] == "BUY",
            }
        )
        total = sum(D(t["qty"]) for t in fills)
        row.update(
            executedQty=str(total),
            cummulativeQuoteQty=str(sum(D(t["qty"]) * D(t["price"]) for t in fills)),
            status="FILLED" if total == D(row["origQty"]) else "PARTIALLY_FILLED",
        )

    def bar(self, offset, o, h, lo, c):
        stamp = FORMED + offset * MINUTE
        self.feed[MINUTE, stamp] = Bar(stamp, D(o), D(h), D(lo), D(c))


@pytest_asyncio.fixture
async def harness(monkeypatch):
    for key in (
        "ZONE_LADDER_MOCK_ENABLED",
        "BINANCE_SPOT_DEMO_ENABLED",
        "MOCK_STRATEGY_ENABLED",
    ):
        monkeypatch.setenv(key, "true")
    recorder = MemoryRecorder()
    exchange = FakeExchange(recorder)
    client = BinanceSpotDemoExecutionClient(api_key="unit-test", api_secret="unit-test")
    await client.aclose()
    transport = httpx.MockTransport(exchange.reply)
    async with httpx.AsyncClient(
        base_url="https://demo-api.binance.com",
        transport=transport,
    ) as http:
        client._client = http
        demo = SimpleNamespace(client=client, account_ref="fixture", futures=False)
        orders = Orders(
            demo, recorder, account_ref="fixture", clock=lambda: exchange.now
        )
        yield (
            Runner(MarketData(http), orders, MemoryJournal(), account_ref="fixture"),
            exchange,
        )


async def entry(runner, zone=ZONE, *, dry_run=False):
    episode = await runner.admit(zone, set(), zone.formed, dry_run=dry_run)
    assert episode.active
    await runner.advance(episode, zone.formed, dry_run=dry_run, confirm=not dry_run)
    return episode


async def tick(runner, episode, minute):
    # Load from JSON on every pass to exercise the same restart boundary as the CLI.
    current = (await runner.journal.list("fixture"))[0]
    assert current.zone.key == episode.zone.key
    await runner.advance(current, minute, dry_run=False, confirm=True)
    return current


@pytest.mark.asyncio
async def test_box_places_three_capped_gtc_rungs(harness):
    runner, exchange = harness
    await entry(runner)
    assert [(D(o["price"]), o["timeInForce"]) for o in exchange.posts] == [
        (100, "GTC"),
        (96, "GTC"),
        (92, "GTC"),
    ]
    notionals = [D(o["origQty"]) * D(o["price"]) for o in exchange.posts]
    assert notionals == [D("75"), D("74.976"), D("149.960")]
    assert sum(notionals) <= 300


@pytest.mark.asyncio
async def test_same_minute_ordering_matches_research(harness):
    runner, exchange = harness
    episode = await entry(runner)
    exchange.fill(0, "0.750", "100", FORMED)
    exchange.bar(0, 105, 111, 99, 105)  # first-fill minute reaching T1 is ignored
    await tick(runner, episode, FORMED + MINUTE)
    assert len(exchange.posts) == 3
    exchange.bar(1, 105, 122, 100, 105)  # T1, new stop, and T2 all crossed
    await tick(runner, episode, FORMED + 2 * MINUTE)
    assert len(exchange.cancels) == 2
    assert D(exchange.posts[3]["price"]) == 110
    assert D(exchange.posts[3]["origQty"]) == D("0.375")
    exchange.fill(3, "0.375", "110", FORMED + 2 * MINUTE)
    await tick(runner, episode, FORMED + 2 * MINUTE)
    assert D(exchange.posts[4]["price"]) == 100
    assert D(exchange.posts[4]["origQty"]) == D("0.375")
    exchange.fill(4, "0.375", "100", FORMED + 2 * MINUTE)
    finished = await tick(runner, episode, FORMED + 3 * MINUTE)
    assert finished.status == "t1_be"
    assert finished.average == 100
    arrays = tuple(
        np.array(values + [105] * (LIFE // MINUTE - 2))
        for values in (
            [105, 105],
            [111, 122],
            [99, 100],
            [105, 105],
        )
    )
    research_candidate = SimpleNamespace(
        **{
            key: float(getattr(ZONE, key))
            for key in ("top", "mid", "bottom", "stop", "t1", "risk")
        }
    )
    reference = simulate(arrays, research_candidate, 0, 60)
    assert reference["amb_fill_target"] and reference["amb_t1_stop"]
    assert reference["exit"] == "t1_be"
    result = await recorded_research_r(
        runner,
        exchange,
        finished,
        [(105, 111, 99, 105), (105, 122, 100, 105)],
        default=(105, 105, 105, 105),
    )
    assert float(result) == pytest.approx(reference["net_R"])


@pytest.mark.asyncio
async def test_stop_precedes_t1_and_cancels_partially_filled_ladder(harness):
    runner, exchange = harness
    episode = await entry(runner)
    exchange.fill(0, "0.300", "100", FORMED)
    exchange.bar(0, 100, 102, 99, 100)
    await tick(runner, episode, FORMED + MINUTE)
    exchange.bar(1, 95, 112, 87, 89)
    exchange.bid = "89"
    current = await tick(runner, episode, FORMED + 2 * MINUTE)
    assert current.trigger == "stop"
    assert len(exchange.cancels) == 3
    assert D(exchange.posts[-1]["origQty"]) == D("0.300")
    assert D(exchange.posts[-1]["price"]) == 88
    assert exchange.posts[-1]["timeInForce"] == "IOC"


@pytest.mark.asyncio
async def test_bnb_stop_holds_when_fee_balance_exceeds_candidate_inventory(
    harness, monkeypatch, capsys
):
    runner, exchange = harness
    zone = ZONE.model_copy(update={"symbol": "BNBUSDT"})
    await entry(runner, zone)
    exchange.fill(0, ".672", "100", FORMED, commission=".001", asset="BNB")
    exchange.free_bnb = ".672"
    exchange.bar(0, 95, 99, 87, 89)
    exchange.bid = "89"
    real_bars = runner.market.bars

    async def bars(symbol, step, start, end):
        if symbol != "BNBUSDT" or step == HOUR:
            return []
        return await real_bars(symbol, step, start, end)

    monkeypatch.setattr(runner.market, "bars", bars)

    assert await runner.run(FORMED + MINUTE, dry_run=False, confirm=True)

    current = (await runner.journal.list("fixture"))[0]
    assert current.trigger == "stop"
    assert len(exchange.posts) == 3
    assert not any(row["side"] == "SELL" for row in exchange.posts)
    assert "ExpectedHold: sell_inventory_unproven" in capsys.readouterr().out


def test_cli_includes_value_error_message(monkeypatch, capsys):
    import sys

    from scripts import zone_ladder_mock

    def fail(awaitable):
        awaitable.close()
        raise ValueError("invalid fixture value")

    monkeypatch.setattr(zone_ladder_mock.asyncio, "run", fail)
    monkeypatch.setattr(sys, "argv", ["zone_ladder_mock.py", "--once", "--dry-run"])

    assert zone_ladder_mock.cli() == 1
    assert "실행 종료 (ValueError: invalid fixture value)" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_expiry_cancels_and_closes_at_last_minute(harness):
    runner, exchange = harness
    episode = await entry(runner)
    episode.cursor = ZONE.expiry - MINUTE
    await runner.journal.save("fixture", episode)
    exchange.fill(0, "0.750", "100", FORMED)
    exchange.bar(LIFE // MINUTE - 1, 100, 102, 98, 99)
    exchange.bid = "99"
    assert (await tick(runner, episode, ZONE.expiry)).trigger == "expiry"
    assert len(exchange.cancels) == 2
    assert D(exchange.posts[-1]["price"]) == 99


@pytest.mark.asyncio
async def test_uncertain_post_is_looked_up_and_never_resent(harness):
    runner, exchange = harness
    exchange.fail_post = True
    with pytest.raises(httpx.ReadTimeout):
        await entry(runner)
    exchange.found = False
    with pytest.raises(Unresolved, match="order_lookup_missing"):
        await tick(runner, Episode(zone=ZONE, cursor=FORMED), FORMED)
    assert len(exchange.posts) == 1 and not exchange.cancels
    exchange.fail_post, exchange.found = False, True
    await tick(runner, Episode(zone=ZONE, cursor=FORMED), FORMED)
    assert len(exchange.posts) == 3


@pytest.mark.asyncio
async def test_dry_run_and_refusals_send_and_write_nothing(harness, monkeypatch):
    runner, exchange = harness
    await entry(runner, dry_run=True)
    assert not exchange.posts and not exchange.cancels
    assert not runner.journal.rows and not runner.orders.recorder.rows
    bearish = ZONE.model_copy(
        update={"sign": -1, "exclusion": "skipped_spot_long_only"}
    )
    assert (
        await runner.admit(bearish, set(), FORMED, dry_run=False)
    ).status == "skipped_spot_long_only"
    assert (
        await runner.admit(ZONE, {"BTCUSDT"}, FORMED, dry_run=False)
    ).status == "symbol_cap"
    assert (
        await runner.admit(ZONE, set("ABCDEF"), FORMED, dry_run=False)
    ).status == "candidate_cap"
    exchange.free_usdt = "200"
    assert (
        await runner.admit(ZONE, set(), FORMED, dry_run=False)
    ).status == "insufficient_free_balance"
    assert not exchange.posts and not exchange.cancels
    for value in ("false", "TRUE", ""):
        monkeypatch.setenv("ZONE_LADDER_MOCK_ENABLED", value)
        with pytest.raises(ValueError, match="ZONE_LADDER_MOCK_ENABLED"):
            await runner.run(FORMED, dry_run=False, confirm=True)
    monkeypatch.setenv("ZONE_LADDER_MOCK_ENABLED", "true")
    with pytest.raises(ValueError, match="confirm"):
        await runner.run(FORMED, dry_run=False, confirm=False)
    assert not exchange.posts and not exchange.cancels


@pytest.mark.asyncio
async def test_detected_hourly_box_reaches_order_recorder(harness):
    runner, exchange = harness
    hours = [Bar(i * HOUR, D(105), D(107), D(103), D(106)) for i in range(200)]
    hours[190] = Bar(190 * HOUR, D(105), D(130), D(103), D(106))
    hours[-2] = Bar(198 * HOUR, D(100), D(102), D(88), D(92))
    hours[-1] = Bar(199 * HOUR, D(92), D(104), D(91), D(103))
    ob = next(zone for zone in detect_latest("BTCUSDT", hours) if zone.arm == "ob")
    assert (ob.top, ob.bottom, ob.stop, ob.t1) == (100, 92, 88, 130)
    await entry(runner, ob)
    assert [D(order["price"]) for order in exchange.posts] == [100, 96, 92]


def test_fvg_geometry_and_bearish_skip():
    hours = [Bar(i * HOUR, D(105), D(107), D(103), D(106)) for i in range(200)]
    hours[-3] = Bar(197 * HOUR, D(93), D(97), D(90), D(95))
    current = next(
        zone for zone in detect_latest("BTCUSDT", hours) if zone.arm == "fvg"
    )
    assert (current.top, current.bottom, current.t1) == (103, 97, 107)
    hours[-3] = Bar(197 * HOUR, D(115), D(117), D(113), D(116))
    bearish = next(
        zone for zone in detect_latest("BTCUSDT", hours) if zone.arm == "fvg"
    )
    assert bearish.exclusion == "skipped_spot_long_only"


@pytest.mark.asyncio
async def test_missing_minute_at_expiry_cancels_working_rungs(harness):
    runner, exchange = harness
    episode = await entry(runner)
    episode.cursor = ZONE.expiry - MINUTE
    await runner.journal.save("fixture", episode)
    finished = await tick(runner, episode, ZONE.expiry)
    assert finished.status == "unfilled"
    assert finished.data_issue == "gap_minutes"
    assert finished.net_r == 0
    assert len(exchange.posts) == len(exchange.cancels) == 3


@pytest.mark.asyncio
async def test_fvg_t1_freezes_at_first_hour_with_contact(harness):
    runner, exchange = harness
    zone = ZONE.model_copy(update={"arm": "fvg", "t1": D(105)})
    episode = await entry(runner, zone)
    for minute in range(60):
        exchange.bar(minute, 105, 112, 101, 107)
    updated = await tick(runner, episode, FORMED + HOUR)
    assert updated.target == 112
    exchange.bar(60, 105, 125, 99, 110)
    exchange.fill(0, "0.750", "100", FORMED + HOUR)
    updated = await tick(runner, episode, FORMED + HOUR + MINUTE)
    assert updated.target == 112
    assert updated.contact_hour == FORMED + HOUR
    assert len(exchange.posts) == 3


@pytest.mark.asyncio
async def test_remainder_reaches_t2_after_t1(harness):
    runner, exchange = harness
    episode = await entry(runner)
    exchange.fill(0, "0.750", "100", FORMED)
    exchange.bar(0, 105, 106, 100, 105)
    await tick(runner, episode, FORMED + MINUTE)
    exchange.bar(1, 105, 112, 104, 110)
    await tick(runner, episode, FORMED + 2 * MINUTE)
    exchange.fill(3, "0.375", "110", FORMED + 2 * MINUTE)
    exchange.bar(2, 115, 121, 111, 120)
    await tick(runner, episode, FORMED + 3 * MINUTE)
    assert D(exchange.posts[-1]["price"]) == 120
    assert D(exchange.posts[-1]["origQty"]) == D("0.375")
    exchange.fill(4, "0.375", "120", FORMED + 3 * MINUTE)
    assert (await tick(runner, episode, FORMED + 4 * MINUTE)).status == "t1_t2"


@pytest.mark.asyncio
async def test_expiry_cancels_proven_orders_even_with_a_lookup_miss(harness):
    runner, exchange = harness
    episode = await entry(runner)
    # Bind all known orders. Keep the second leg's POST outcome unresolved.
    exchange.hidden.add(2)
    exchange.symbol_trades = [{"symbol": ZONE.symbol, "orderId": 2, "isBuyer": True}]
    with pytest.raises(Unresolved):
        await tick(runner, episode, ZONE.expiry)
    assert len(exchange.cancels) == 2
    assert len(exchange.posts) == 3
    assert (await runner.journal.list("fixture"))[0].active


@pytest.mark.parametrize("expiry", [False, True])
@pytest.mark.asyncio
async def test_min_notional_dust_closes_confirmed_remainder(harness, expiry):
    runner, exchange = harness
    episode = await entry(runner)
    exchange.fill(0, "0.020", "100", FORMED)
    if expiry:
        episode.cursor = ZONE.expiry - MINUTE
        await runner.journal.save("fixture", episode)
        exchange.bar(LIFE // MINUTE - 1, 100, 101, 95, 100)
        now = ZONE.expiry
    else:
        exchange.bar(0, 100, 101, 85, 88)
        now = FORMED + MINUTE
    finished = await tick(runner, episode, now)
    assert not finished.active and finished.dust == D("0.020")
    assert len(exchange.cancels) == 3
    assert len(exchange.posts) == 3


@pytest.mark.asyncio
async def test_no_fresh_t1_gtc_at_expiry(harness):
    runner, exchange = harness
    episode = await entry(runner)
    episode.cursor = ZONE.expiry - MINUTE
    await runner.journal.save("fixture", episode)
    exchange.fill(0, "0.750", "100", FORMED)
    exchange.bar(LIFE // MINUTE - 1, 105, 111, 99, 104)
    assert (await tick(runner, episode, ZONE.expiry)).trigger == "expiry"
    assert exchange.posts[-1]["timeInForce"] == "IOC"
    assert D(exchange.posts[-1]["origQty"]) == D("0.750")


@pytest.mark.asyncio
async def test_aged_lookup_miss_needs_complete_empty_trades(harness, monkeypatch):
    from datetime import UTC, datetime, timedelta

    from app.services.brokers.binance.spot_demo import zone_ladder as venue

    class TestClock(datetime):
        value = datetime(2026, 12, 14, tzinfo=UTC)

        @classmethod
        def now(cls, tz):
            return cls.value

    monkeypatch.setattr(venue, "datetime", TestClock)
    runner, exchange = harness
    exchange.fail_post = True
    with pytest.raises(httpx.ReadTimeout):
        await entry(runner)
    zone = (await runner.journal.list("fixture"))[0]
    leg = zone.legs[0]
    exchange.hidden.add(1)
    with pytest.raises(Unresolved):
        await runner.orders.read(ZONE, leg, dry_run=False)
    TestClock.value += timedelta(minutes=6)
    for trades in ([{"orderId": 1}], [{}] * 1000):
        exchange.symbol_trades = trades
        with pytest.raises(Unresolved):
            await runner.orders.read(ZONE, leg, dry_run=False)
    exchange.symbol_trades = []
    assert (await runner.orders.read(ZONE, leg, dry_run=False)).terminal
    assert (await runner.orders.read(ZONE, leg, dry_run=True)).terminal
    assert len(exchange.posts) == 1


async def recorded_research_r(runner, exchange, episode, bars, *, default):
    for i in range(LIFE // MINUTE):
        exchange.bar(i, *(bars[i] if i < len(bars) else default))
    for i in range(LIFE // HOUR):
        start = FORMED + i * HOUR
        exchange.feed[HOUR, start] = Bar(start, D(105), D(123), D(95), D(105))
    await runner.record_contact(episode, dry_run=False)
    return episode.research_r


@pytest.mark.asyncio
async def test_two_rung_research_average_wins_over_same_minute_t2(harness):
    runner, exchange = harness
    episode = await entry(runner)
    exchange.fill(0, "0.750", "100", FORMED)
    exchange.fill(1, "0.781", "96", FORMED)
    bars = [(105, 107, 96, 99), (105, 123, 98, 110)]
    for i, bar in enumerate(bars):
        exchange.bar(i, *bar)
    await tick(runner, episode, FORMED + 2 * MINUTE)
    assert D(exchange.posts[3]["origQty"]) == D("0.765")
    exchange.fill(3, "0.765", "110", FORMED + 2 * MINUTE)
    after_t1 = await tick(runner, episode, FORMED + 2 * MINUTE)
    assert after_t1.average < 98 and after_t1.trigger == "t2"
    second = exchange.posts[4]
    exchange.fill(4, second["origQty"], second["price"], FORMED + 2 * MINUTE)
    finished = await tick(runner, episode, FORMED + 3 * MINUTE)
    assert finished.status == "t1_t2"
    default = (105, 105, 105, 105)
    series = tuple(
        np.array(col)
        for col in zip(
            *bars,
            *([default] * (LIFE // MINUTE - len(bars))),
            strict=True,
        )
    )
    candidate = SimpleNamespace(
        **{
            key: float(getattr(ZONE, key))
            for key in ("top", "mid", "bottom", "stop", "t1", "risk")
        }
    )
    reference = simulate(series, candidate, 0, 60)
    assert reference["exit"] == "t1_be"
    result = await recorded_research_r(
        runner, exchange, finished, bars, default=default
    )
    assert float(result) == pytest.approx(reference["net_R"])


def test_zone_migration_preserves_metadata_bootstrapped_table():
    from io import StringIO
    from runpy import run_path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migration = run_path("alembic/versions/20261214_hk8932_zone_ladder.py")
    output = StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql",
        opts={"as_sql": True, "output_buffer": output},
    )
    with Operations.context(context):
        migration["upgrade"]()
    sql = output.getvalue()
    assert "CREATE TABLE IF NOT EXISTS review.zone_ladder_mock_candidates" in sql
    assert "CREATE UNIQUE INDEX IF NOT EXISTS uq_zone_ladder_mock_active_symbol" in sql


@pytest.mark.asyncio
async def test_old_hour_gap_cannot_block_today_discovery(harness, monkeypatch):
    from app.services.zone_ladder_mock import runner as zone_runner

    runner, _ = harness
    old_zone = ZONE.model_copy(update={"formed": FORMED - 300 * HOUR})
    await runner.journal.save(
        "fixture",
        Episode(
            zone=old_zone,
            cursor=old_zone.expiry,
            status="unfilled",
        ),
    )
    read = runner.market.bars

    async def bars(symbol, step, start, end):
        if step == HOUR and start == FORMED - 200 * HOUR:
            return [Bar(start, D(105), D(106), D(104), D(105))]
        return await read(symbol, step, start, end)

    monkeypatch.setattr(runner.market, "bars", bars)
    monkeypatch.setattr(
        zone_runner,
        "detect_latest",
        lambda symbol, hours: [ZONE] if symbol == ZONE.symbol else [],
    )
    assert await runner.run(FORMED, dry_run=False, confirm=True)
    rows = await runner.journal.list("fixture")
    assert any(e.zone.formed == FORMED and e.active for e in rows)
    assert not next(e for e in rows if e.zone == old_zone).contact_done


@pytest.mark.asyncio
async def test_lock_wait_decides_as_of_post_wait_time(harness, monkeypatch):
    from app.services.zone_ladder_mock import runner as zone_runner

    runner, exchange = harness
    # The account stayed busy until the contact candle closed; the pass must
    # decide as of the post-lock clock, not the pre-wait timestamp.
    exchange.now = FORMED + MINUTE + 1
    contact = {(MINUTE, FORMED): Bar(FORMED, D(105), D(106), D(99), D(104))}

    async def bars(symbol, step, start, end):
        if step == HOUR:
            return []
        return [
            bar
            for (kind, stamp), bar in contact.items()
            if kind == step and start <= stamp < end
        ]

    monkeypatch.setattr(runner.market, "bars", bars)
    monkeypatch.setattr(
        zone_runner,
        "detect_latest",
        lambda symbol, hours: [ZONE] if symbol == ZONE.symbol else [],
    )
    assert await runner.run(FORMED + MINUTE - 1, dry_run=False, confirm=True)
    episode = next(
        e for e in await runner.journal.list("fixture") if e.zone.key == ZONE.key
    )
    assert episode.status == "contact_before_dispatch"
    assert not exchange.posts


@pytest.mark.asyncio
async def test_expiry_lookup_recovery_replays_final_minute_stop(harness):
    runner, exchange = harness
    episode = await entry(runner)
    episode.cursor = ZONE.expiry - MINUTE
    await runner.journal.save("fixture", episode)
    exchange.fill(0, "0.750", "100", FORMED)
    exchange.hidden.add(2)
    exchange.bar(LIFE // MINUTE - 1, 95, 96, 87, 92)
    exchange.bid = "95"
    with pytest.raises(Unresolved):
        await tick(runner, episode, ZONE.expiry)
    exchange.hidden.clear()
    recovered = await tick(runner, episode, ZONE.expiry + MINUTE)
    assert recovered.trigger == "stop"
    assert D(exchange.posts[-1]["price"]) == 88


@pytest.mark.parametrize("signal_low", [95, 104])
@pytest.mark.asyncio
async def test_delayed_t1_fill_does_not_apply_average_to_earlier_candle(
    harness, signal_low
):
    runner, exchange = harness
    episode = await entry(runner)
    exchange.fill(0, "0.750", "100", FORMED)
    for i, bar in enumerate([(105, 107, 99, 105), (105, 111, signal_low, 110)]):
        exchange.bar(i, *bar)
    await tick(runner, episode, FORMED + 2 * MINUTE)
    exchange.bar(2, 105, 106, 95, 97)
    exchange.bar(3, 106, 111, 103, 110)
    exchange.fill(3, ".375", "110", FORMED + 3 * MINUTE)
    current = await tick(runner, episode, FORMED + 4 * MINUTE)
    assert current.t1_done
    assert current.trigger is None
    assert len(exchange.posts) == 4


@pytest.mark.asyncio
async def test_rejected_first_buy_does_not_allow_entries_after_contact(harness):
    runner, exchange = harness
    episode = await runner.admit(ZONE, set(), FORMED, dry_run=False)
    leg = episode.legs[0]
    exchange.fail_post = True
    with pytest.raises(httpx.ReadTimeout):
        await runner.advance(episode, FORMED, dry_run=False, confirm=True)
    exchange.fail_post = False
    cid = runner.orders.cid(ZONE, leg)
    await runner.orders.recorder.confirm_binance_spot_absence(
        cid, account_ref="fixture"
    )
    exchange.bar(0, 105, 106, 99, 101)
    current = await tick(runner, episode, FORMED + MINUTE)
    assert current.status == "contact_before_dispatch"
    assert len(exchange.posts) == 1


@pytest.mark.asyncio
async def test_stop_cancel_failure_reports_unsuccessful_pass(harness):
    runner, exchange = harness
    episode = await entry(runner)
    exchange.fill(0, ".100", "100", FORMED)
    exchange.bar(0, 97, 99, 86, 91)
    exchange.fail_cancel = True
    with pytest.raises(Unresolved, match="cancel"):
        await tick(runner, episode, FORMED + MINUTE)
    assert len(exchange.posts) == 3


@pytest.mark.asyncio
async def test_stop_cancel_failure_remains_a_failed_pass(harness, monkeypatch, capsys):
    runner, exchange = harness
    await entry(runner)
    exchange.fill(0, ".100", "100", FORMED)
    exchange.bar(0, 97, 99, 86, 91)
    exchange.fail_cancel = True
    real_bars = runner.market.bars

    async def bars(symbol, step, start, end):
        if symbol != ZONE.symbol or step == HOUR:
            return []
        return await real_bars(symbol, step, start, end)

    monkeypatch.setattr(runner.market, "bars", bars)
    assert not await runner.run(FORMED + MINUTE, dry_run=False, confirm=True)
    assert "Unresolved: cancel_evidence_pending" in capsys.readouterr().out


def test_runner_http_status_error_does_not_log_signed_url(harness, capsys):
    runner, _ = harness
    request = httpx.Request(
        "GET", "https://demo-api.binance.com/api/v3/order?signature=secret"
    )
    error = httpx.HTTPStatusError(
        f"Server error '500' for url '{request.url}'",
        request=request,
        response=httpx.Response(500, request=request),
    )

    runner._error("BNBUSDT", error)

    output = capsys.readouterr().out
    assert "HTTPStatusError: HTTP 500" in output
    assert "signature" not in output and "secret" not in output


@pytest.mark.asyncio
async def test_too_small_t1_half_keeps_full_inventory_on_original_stop(harness):
    runner, exchange = harness
    episode = await entry(runner)
    exchange.fill(0, ".060", "100", FORMED)
    exchange.bar(0, 105, 109, 99, 104)
    exchange.bar(1, 105, 111, 100, 109)
    current = await tick(runner, episode, FORMED + 2 * MINUTE)
    assert current.t1_refusal == "below_min_notional"
    assert not current.t1_done and current.active and len(exchange.posts) == 3
    exchange.bar(2, 95, 98, 87, 89)
    await tick(runner, current, FORMED + 3 * MINUTE)
    assert D(exchange.posts[-1]["origQty"]) == D(".060")


@pytest.mark.asyncio
async def test_research_gap_stays_pending_until_closed_window_recovers(harness):
    runner, exchange = harness
    rec = await entry(runner)
    rec.status = "unfilled"
    rec.data_issue = "gap_minutes"
    for i in range(LIFE // HOUR):
        start = FORMED + i * HOUR
        exchange.feed[HOUR, start] = Bar(start, D(105), D(106), D(103), D(105))
    await runner.record_contact(rec, dry_run=False)
    current = (await runner.journal.list("fixture"))[0]
    assert current.contact_done and current.research_r is None
    assert current.reporting_pending
    for i in range(LIFE // MINUTE):
        exchange.bar(i, 105, 106, 103, 105)
    await runner.record_contact(current, dry_run=False)
    assert current.research_r == D(0) and not current.reporting_pending
    assert not current.active and current.data_issue == "gap_minutes"


@pytest.mark.asyncio
async def test_invalid_final_candle_uses_expiry_bid_fallback(harness):
    runner, exchange = harness
    episode = await entry(runner)
    episode.cursor = ZONE.expiry - MINUTE
    await runner.journal.save("fixture", episode)
    exchange.fill(0, ".100", "100", FORMED)
    exchange.bar(LIFE // MINUTE - 1, 0, 99, 95, 98)
    exchange.bid = "97"
    current = await tick(runner, episode, ZONE.expiry)
    assert current.data_issue == "gap_minutes"
    assert D(exchange.posts[-1]["price"]) == 97
    assert len(exchange.cancels) == 3


@pytest.mark.parametrize("malformed_execution", [False, True])
@pytest.mark.asyncio
async def test_expiry_cancels_order_with_verified_identity_and_missing_fills(
    harness,
    malformed_execution,
):
    runner, exchange = harness
    episode = await entry(runner)
    exchange.fill(0, ".100", "100", FORMED)
    exchange.fills.clear()  # order still says PARTIALLY_FILLED
    if malformed_execution:
        exchange.posts[0]["executedQty"] = "unreadable"
    with pytest.raises(Unresolved):
        await tick(runner, episode, ZONE.expiry)
    assert len(exchange.cancels) == 3
    assert len(exchange.posts) == 3
    assert (await runner.journal.list("fixture"))[0].active


@pytest.mark.asyncio
async def test_valid_post_ack_binds_id_before_any_fill_accounting(harness):
    runner, _ = harness
    episode = await entry(runner)
    cid = runner.orders.cid(ZONE, episode.legs[0])
    row = runner.orders.recorder.rows[cid]
    assert row.broker_order_id == "1" and row.status == "accepted"
    assert "zone_evidence" not in row.meta


def test_report_compares_only_matched_episodes(capsys):
    from scripts.zone_ladder_mock import report

    report(
        [
            Episode(zone=ZONE, cursor=FORMED, net_r=D("2"), research_r=D("1")),
            Episode(zone=ZONE, cursor=FORMED, net_r=D("100")),
            Episode(zone=ZONE, cursor=FORMED, research_r=D("50")),
        ]
    )
    row = next(
        line
        for line in capsys.readouterr().out.splitlines()
        if line.startswith("ob | 1h")
    )
    assert " | 2.0000 | 1.0000 | " in row


@pytest.mark.asyncio
async def test_absence_window_ignores_only_proven_sibling_and_opposite_trades(harness):
    from datetime import UTC, datetime, timedelta

    runner, exchange = harness
    episode = await runner.admit(ZONE, set(), FORMED, dry_run=False)
    await runner.orders.submit(ZONE, episode.legs[0], confirm=True)
    exchange.fail_post = True
    missing = episode.legs[1]
    with pytest.raises(httpx.ReadTimeout):
        await runner.orders.submit(ZONE, missing, confirm=True)
    exchange.hidden.add(2)
    row = runner.orders.recorder.rows[runner.orders.cid(ZONE, missing)]
    row.meta["zone_claimed_at"] = (datetime.now(UTC) - timedelta(minutes=6)).isoformat()
    await runner.orders.read(ZONE, episode.legs[0], dry_run=False)
    exchange.symbol_trades = [
        {"symbol": ZONE.symbol, "orderId": 1, "isBuyer": True},
        {"symbol": ZONE.symbol, "orderId": 8, "isBuyer": False},
    ]
    proof = await runner.orders.read(
        ZONE, missing, dry_run=False, siblings=episode.legs
    )
    assert proof.terminal and not proof.order_id
    assert len(exchange.posts) == 2


@pytest.mark.asyncio
async def test_proven_unplaced_t1_retries_under_new_order_id(harness):
    runner, exchange = harness
    episode = await entry(runner)
    exchange.fill(0, ".750", "100", FORMED)
    exchange.bar(0, 105, 106, 99, 104)
    exchange.bar(1, 105, 111, 102, 108)
    exchange.fail_post = True
    with pytest.raises(httpx.ReadTimeout):
        await tick(runner, episode, FORMED + 2 * MINUTE)
    current = (await runner.journal.list("fixture"))[0]
    first = current.legs[-1]
    cid = runner.orders.cid(ZONE, first)
    await runner.orders.recorder.confirm_binance_spot_absence(
        cid, account_ref="fixture"
    )
    exchange.fail_post = False
    exchange.bar(2, 105, 107, 104, 106)
    await tick(runner, current, FORMED + 3 * MINUTE)
    assert len(exchange.posts) == 5
    assert exchange.posts[-1]["clientOrderId"] != cid
    assert D(exchange.posts[-1]["origQty"]) == D(".375")


@pytest.mark.asyncio
async def test_dust_mark_uses_recorded_price_with_cost_model(harness):
    runner, exchange = harness
    episode = await entry(runner)
    episode.cursor = ZONE.expiry - MINUTE
    await runner.journal.save("fixture", episode)
    exchange.fill(0, ".020", "100", FORMED)
    exchange.bar(LIFE // MINUTE - 1, 100, 101, 99, 100)
    finished = await tick(runner, episode, ZONE.expiry)
    risk = sum(leg.qty * (leg.price - ZONE.stop) for leg in finished.legs)
    assert finished.net_r == -D(".004") / risk


@pytest.mark.asyncio
async def test_gtc_deadline_rechecked_after_send_claim(harness):
    runner, exchange = harness
    episode = await runner.admit(ZONE, set(), FORMED, dry_run=False)
    observed_times = iter((ZONE.expiry - 1, ZONE.expiry))
    runner.orders.clock = lambda: next(observed_times)
    with pytest.raises(Unresolved, match="gtc_window_expired"):
        await runner.orders.submit(ZONE, episode.legs[0], confirm=True)
    assert not exchange.posts
    assert (
        await runner.orders.read(ZONE, episode.legs[0], dry_run=True)
    ).status == "REJECTED"


@pytest.mark.asyncio
async def test_late_t1_evidence_replays_already_read_execution_minute(harness):
    runner, exchange = harness
    episode = await entry(runner)
    exchange.fill(0, ".750", "100", FORMED)
    for i, bar in enumerate(
        [
            (105, 107, 99, 105),
            (105, 111, 104, 110),
            (105, 106, 104, 105),
            (106, 111, 95, 110),
        ]
    ):
        exchange.bar(i, *bar)
    await tick(runner, episode, FORMED + 2 * MINUTE)
    no_fill = await tick(runner, episode, FORMED + 4 * MINUTE)
    assert not no_fill.t1_done and no_fill.cursor == FORMED + 4 * MINUTE
    exchange.fill(3, ".375", "110", FORMED + 3 * MINUTE)
    exchange.bar(4, 105, 107, 104, 106)
    recovered = await tick(runner, episode, FORMED + 5 * MINUTE)
    assert recovered.trigger == "stop"
    assert D(exchange.posts[-1]["price"]) == 100


async def pending_exit(harness, monkeypatch, *, symbol="BTCUSDT", trigger="stop"):
    runner, exchange = harness
    zone = ZONE.model_copy(update={"symbol": symbol})
    episode = await entry(runner, zone)
    for i in range(3):
        index = len(exchange.posts) - 3 + i
        exchange.fill(index, ".224", exchange.posts[index]["price"], FORMED)
    episode.trigger = trigger
    episode.trigger_price = zone.stop
    episode.cursor = FORMED + MINUTE
    if trigger == "expiry":
        episode.contact_done = episode.research_done = True
    await runner.journal.save("fixture", episode)

    real_bars = runner.market.bars

    async def bars(symbol, step, start, end):
        if step == HOUR:
            return []
        return await real_bars(symbol, step, start, end)

    monkeypatch.setattr(runner.market, "bars", bars)
    return episode


@pytest.mark.asyncio
@pytest.mark.parametrize("unclear", [None, "sending", "uncertain"])
async def test_prune_only_unsent_old_exits(harness, monkeypatch, unclear):
    from app.services.zone_ladder_mock.journal import Leg

    runner, exchange = harness
    episode = await pending_exit(harness, monkeypatch)
    exchange.free_btc = ".58904768"
    for minute in range(FORMED // MINUTE - 7000, FORMED // MINUTE):
        episode.legs.append(
            Leg(
                name=f"stop-{minute}",
                side="sell",
                qty=D(".672"),
                price=D(88),
                tif="IOC",
            )
        )
    if unclear:
        cid = runner.orders.cid(episode.zone, episode.legs[-1])
        exchange.recorder.rows[cid] = SimpleNamespace(
            status=unclear, meta={}, broker_order_id=None
        )
    await runner.journal.save("fixture", episode)
    before = episode.model_dump(mode="json")
    before.pop("shortage_minute", None)
    runner.journal.rows[episode.zone.key] = before
    await runner.run(FORMED + MINUTE, dry_run=True, confirm=False)
    assert runner.journal.rows[episode.zone.key] == before
    ok = await runner.run(FORMED + MINUTE, dry_run=False, confirm=True)
    saved = (await runner.journal.list("fixture"))[0]
    assert len(saved.legs) == (4 if unclear else 3)
    assert saved.legs == episode.legs[:3] + (episode.legs[-1:] if unclear else [])
    assert ok == (unclear is None)
    assert len(exchange.posts) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", ["stop", "expiry"])
async def test_short_exit_waits_an_hour_then_sells_only_free_lots(
    harness, monkeypatch, trigger
):
    runner, exchange = harness
    episode = await pending_exit(harness, monkeypatch, trigger=trigger)
    exchange.free_btc = ".58904768"
    start = episode.zone.expiry if trigger == "expiry" else FORMED + MINUTE
    for offset in range(60):
        assert await runner.run(start + offset * MINUTE, dry_run=False, confirm=True)
        saved = (await runner.journal.list("fixture"))[0]
        assert saved.active and saved.legs == episode.legs
        assert saved.shortage_minute == start // MINUTE
        assert len(exchange.posts) == len(exchange.recorder.rows) == 3
    assert await runner.run(start + HOUR, dry_run=False, confirm=True)
    assert len(exchange.posts) == 4
    assert exchange.posts[-1]["timeInForce"] == "IOC"
    assert D(exchange.posts[-1]["origQty"]) == D(".589")
    exchange.fill(3, ".589", "88", start + HOUR)
    exchange.free_btc = ".00004768"
    assert await runner.run(start + HOUR + MINUTE, dry_run=False, confirm=True)
    saved = (await runner.journal.list("fixture"))[0]
    assert saved.status == "exit_unfunded"
    assert saved.dust == D(".083") and saved.dust_price == D(exchange.bid)
    assert saved.dust_reason == "insufficient_free_balance" and saved.net_r is None
    assert len(exchange.posts) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("free", "reason"),
    [(".672", "sell_inventory_unproven"), (".58904768", "insufficient_free_balance")],
)
async def test_bnb_shared_inventory_expires_without_sell(
    harness, monkeypatch, free, reason
):
    runner, exchange = harness
    episode = await pending_exit(harness, monkeypatch, symbol="BNBUSDT")
    exchange.free_bnb = free
    exchange.locked_bnb = ".229"
    exchange.bid = "91"
    assert await runner.run(FORMED + MINUTE, dry_run=False, confirm=True)
    saved = await tick(runner, episode, FORMED + MINUTE + HOUR)
    assert not saved.active and saved.status == "exit_unfunded"
    assert saved.dust == D(".672") and saved.dust_price == 91
    assert saved.dust_reason == reason and saved.net_r is None
    assert saved.legs == episode.legs and len(exchange.posts) == 3


@pytest.mark.asyncio
async def test_balance_recovers_before_deadline(harness, monkeypatch):
    runner, exchange = harness
    episode = await pending_exit(harness, monkeypatch)
    exchange.free_btc = "0"
    assert await runner.run(FORMED + MINUTE, dry_run=False, confirm=True)
    exchange.free_btc = ".672"
    now = FORMED + 31 * MINUTE
    sent = await tick(runner, episode, now)
    assert D(exchange.posts[3]["origQty"]) == D(".672")
    assert sent.shortage_minute is None
    exchange.fill(3, ".672", "88", now)
    saved = await tick(runner, episode, now + MINUTE)
    assert saved.status == "stopped" and saved.net_r is not None
    assert saved.shortage_minute is None


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["t1", "t2"])
async def test_target_hold_has_no_deadline_and_yields_to_stop(
    harness, monkeypatch, target
):
    runner, exchange = harness
    episode = await pending_exit(harness, monkeypatch, trigger=target)
    episode.trigger_minute = FORMED + MINUTE
    episode.trigger_price = ZONE.t1
    episode.t1_done = target == "t2"
    episode.average = D(100)
    await runner.journal.save("fixture", episode)
    exchange.free_btc = "0"
    assert await runner.run(FORMED + MINUTE, dry_run=False, confirm=True)
    held = (await runner.journal.list("fixture"))[0]
    assert held.shortage_minute is None and held.legs == episode.legs
    exchange.bar(1, 101, 102, 87, 90)
    exchange.free_btc = ".672"
    saved = await tick(runner, episode, FORMED + 2 * MINUTE)
    assert saved.trigger == "stop"
    assert exchange.posts[3]["timeInForce"] == "IOC"
    assert D(exchange.posts[3]["origQty"]) == D(".672")


@pytest.mark.asyncio
async def test_short_symbol_does_not_block_another_exit(harness, monkeypatch, capsys):
    runner, exchange = harness
    held = await pending_exit(harness, monkeypatch)
    other = await pending_exit(harness, monkeypatch, symbol="BNBUSDT")
    exchange.free_btc = ".2"
    exchange.free_bnb = ".672"
    assert await runner.run(FORMED + MINUTE, dry_run=False, confirm=True)
    assert (
        f"{held.zone.key} 처리 보류 (ExpectedHold: insufficient_free_balance)"
        in capsys.readouterr().out
    )
    assert exchange.posts[-1]["symbol"] == other.zone.symbol
    assert exchange.posts[-1]["side"] == "SELL"


def test_exit_unfunded_counted_outside_averages(capsys):
    from scripts.zone_ladder_mock import report

    report(
        [
            Episode(
                zone=ZONE, cursor=FORMED, status="exit_unfunded", research_r=D("90")
            ),
            Episode(
                zone=ZONE,
                cursor=FORMED,
                status="stopped",
                net_r=D("2"),
                research_r=D("1"),
            ),
        ]
    )
    output = capsys.readouterr().out
    assert "'exit_unfunded': 1" in output and "'stopped': 1" in output
    assert " | 2.0000 | 1.0000 | " in output


@pytest.mark.asyncio
async def test_uncertain_exit_post_keeps_leg_and_blocks_new_ioc(harness, monkeypatch):
    runner, exchange = harness
    episode = await pending_exit(harness, monkeypatch)
    exchange.fail_post = True
    assert not await runner.run(FORMED + MINUTE, dry_run=False, confirm=True)
    sent = (await runner.journal.list("fixture"))[0]
    assert sent.legs[-1].name == f"stop-{FORMED // MINUTE + 1}"
    exchange.fail_post, exchange.found = False, False
    assert not await runner.run(FORMED + 2 * MINUTE, dry_run=False, confirm=True)
    assert (await runner.journal.list("fixture"))[0].legs == sent.legs
    assert len(exchange.posts) == 4
    assert runner.orders.cid(episode.zone, sent.legs[-1]) in exchange.orders


@pytest.mark.asyncio
@pytest.mark.parametrize("free", [".00099", ".0569"])
async def test_deadline_requires_minimum_lots_and_notional(harness, monkeypatch, free):
    runner, exchange = harness
    episode = await pending_exit(harness, monkeypatch)
    exchange.free_btc = free
    assert await runner.run(FORMED + MINUTE, dry_run=False, confirm=True)
    saved = await tick(runner, episode, FORMED + MINUTE + HOUR)
    assert saved.status == "exit_unfunded" and saved.dust == D(".672")
    assert saved.dust_reason == "insufficient_free_balance"
    assert len(exchange.posts) == 3 and saved.legs == episode.legs


@pytest.mark.asyncio
async def test_held_t1_replays_all_closed_bars_before_retry(harness, monkeypatch):
    runner, exchange = harness
    episode = await pending_exit(harness, monkeypatch, trigger=None)
    exchange.bar(1, 102, 111, 101, 110)
    exchange.free_btc = "0"
    assert await runner.run(FORMED + 2 * MINUTE, dry_run=False, confirm=True)
    held = (await runner.journal.list("fixture"))[0]
    assert held.trigger == "t1" and held.legs == episode.legs
    exchange.bar(2, 103, 105, 99, 101)
    exchange.bar(3, 98, 100, 87, 89)
    exchange.free_btc = ".672"
    saved = await tick(runner, held, FORMED + 4 * MINUTE)
    assert saved.trigger == "stop" and saved.cursor == FORMED + 4 * MINUTE
    assert len(exchange.posts) == 4
    assert exchange.posts[-1]["timeInForce"] == "IOC"
    assert D(exchange.posts[-1]["origQty"]) == D(".672")


@pytest.mark.asyncio
async def test_planned_ioc_defers_resize_until_new_minute(harness, monkeypatch):
    runner, exchange = harness
    episode = await pending_exit(harness, monkeypatch)
    start = FORMED + MINUTE
    exchange.free_btc = ".589"
    assert await runner.run(start, dry_run=False, confirm=True)
    now = start + HOUR
    exchange.free_btc = ".672"

    async def crash_before_claim(*args, **kwargs):
        raise RuntimeError("claim interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(exchange.recorder, "claim", crash_before_claim)
        with pytest.raises(RuntimeError, match="claim interrupted"):
            await tick(runner, episode, now)
    planned = (await runner.journal.list("fixture"))[0].legs[-1]
    cid = runner.orders.cid(episode.zone, planned)
    assert exchange.recorder.rows[cid].status == "planned"
    exchange.free_btc = ".589"
    assert await runner.run(now, dry_run=False, confirm=True)
    assert len(exchange.posts) == 3
    assert (await runner.journal.list("fixture"))[0].legs[-1] == planned
    assert exchange.recorder.rows[cid].qty == D(".672")
    await tick(runner, episode, now + MINUTE)
    assert len(exchange.posts) == 4
    assert exchange.posts[-1]["clientOrderId"] != cid
    assert D(exchange.posts[-1]["origQty"]) == D(".589")


@pytest.mark.asyncio
async def test_rejected_full_exit_preserves_original_deadline(harness, monkeypatch):
    runner, exchange = harness
    episode = await pending_exit(harness, monkeypatch)
    start = FORMED + MINUTE
    exchange.free_btc = ".589"
    assert await runner.run(start, dry_run=False, confirm=True)
    exchange.free_btc = ".672"
    exchange.reject_post = True
    rejected = await tick(runner, episode, start + HOUR - MINUTE)
    cid = runner.orders.cid(episode.zone, rejected.legs[-1])
    assert exchange.recorder.rows[cid].status == "rejected"
    assert rejected.shortage_minute == start // MINUTE
    exchange.reject_post = False
    exchange.free_btc = ".589"
    sent = await tick(runner, episode, start + HOUR)
    assert sent.legs[-2] == rejected.legs[-1]
    assert sent.legs[-1].qty == D(".589")
    assert len(exchange.posts) == 4
    assert D(exchange.posts[-1]["origQty"]) == D(".589")
