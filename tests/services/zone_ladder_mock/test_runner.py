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
from app.services.zone_ladder_mock.venue import MarketData, Orders, Unresolved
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
        return self.rows.setdefault(
            intent.client_order_id,
            SimpleNamespace(
                status="planned",
                meta={},
                broker_order_id=None,
            ),
        )

    async def claim(self, cid):
        row = self.rows[cid]
        if row.status == "planned":
            row.status = "sending"
            return True
        return False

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
        self.free_usdt = "10000"
        self.fail_post = False
        self.bid = "100"
        self.found = True

    def reply(self, request):
        assert request.url.host == "demo-api.binance.com"
        q = request.url.params
        method, path = request.method, request.url.path
        if path.endswith("/exchangeInfo"):
            return httpx.Response(200, json={"symbols": [RULES]})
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
                        {"asset": "BTC", "free": "20", "locked": "0"},
                    ]
                },
            )
        if path.endswith("/myTrades"):
            return httpx.Response(200, json=self.fills.get(q["orderId"], []))
        assert path.endswith("/order")
        if method == "POST":
            cid = q["newClientOrderId"]
            assert self.recorder.rows[cid].status == "sending"
            assert cid not in self.orders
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
        if row is None or not self.found:
            return httpx.Response(400, json={"code": -2013})
        if method == "DELETE":
            self.cancels.append(row["clientOrderId"])
            row.update(status="CANCELED", clientOrderId="venue-cancel-id")
        return httpx.Response(200, json=row)

    def fill(self, index, qty, price, minute):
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
                "commission": "0",
                "commissionAsset": "USDT",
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
        orders = Orders(demo, recorder, account_ref="fixture")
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
    assert float(finished.research_r) == pytest.approx(reference["net_R"])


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
