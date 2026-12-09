"""Resting-limit replay on synthetic tapes (hk 8591). No real market data."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from research.btc_1205_replay import level_fill as L
from research.btc_1205_replay.fetch import Bar
from research.upbit_book_replay import replay as frozen
from research.upbit_book_replay.records import NS, decode_line
from tests.research.upbit_book_replay.fixture import (
    ASKS,
    BASE_S,
    BIDS,
    at,
    book,
    lines,
    marker,
    trade,
)

SIZE = 100_000  # ~33 XRP at 3,000 KRW


def run(records, dist=(0, 100), life=3600, taus=(0,)):
    with L.order_life(life):
        rp = L.LevelReplay(
            "KRW-XRP", [at(t) for t in taus], size_krw=SIZE, dist_bp=dist
        )
        for line in lines(records):
            rp.feed(decode_line(line))
        rp.finish()
    return rp, {r.bp: r for r in L.results_of(rp)}


def tail(start=40, end=4000):
    return [book(s, BIDS, ASKS) for s in range(start, end, 30)]


def test_limit_price_rounds_down_on_the_price_grid() -> None:
    assert L.limit_price(Decimal("60000000"), 0) == Decimal("60000000")
    # 60,000,000 x 0.99 = 59,400,000 exactly; 25 bp = 59,850,000
    assert L.limit_price(Decimal("60000000"), 100) == Decimal("59400000")
    assert L.limit_price(Decimal("60000000"), 25) == Decimal("59850000")
    # 3,000 x 0.9975 = 2,992.5 -> grid 1 -> 2,992
    assert L.limit_price(Decimal("3000"), 25) == Decimal("2992")


def test_a_trade_strictly_through_the_limit_fills_and_is_a_through_reach() -> None:
    # limit at 100 bp below 2,999 = 2,969 (below the 3 displayed levels: queue unknown)
    recs = [
        book(-1, BIDS, ASKS),
        book(1.5, BIDS, ASKS),
        trade(500, 2960, 5, "ASK"),
    ] + tail()
    _, res = run(recs)
    deep = res[100]
    assert deep.limit == Decimal("2969")
    assert deep.queue_ahead is None
    assert deep.reach_kind == "through"
    assert deep.reach_s == 500.0
    assert [(f[0], f[1], f[2], f[3]) for f in deep.fills] == [
        (500.0, Decimal(5), Decimal("2969"), "through")
    ]
    assert deep.filled < deep.qty  # partial: only 5 of ~33


def test_a_touch_at_an_unknown_queue_limit_is_reach_but_not_a_fill() -> None:
    recs = [
        book(-1, BIDS, ASKS),
        book(1.5, BIDS, ASKS),
        trade(500, 2969, 500, "ASK"),
    ] + tail()
    _, res = run(recs)
    deep = res[100]
    assert deep.reach_kind == "touch"
    assert deep.fills == ()


def test_a_buyer_initiated_print_below_the_limit_is_reach_but_never_a_fill() -> None:
    recs = [
        book(-1, BIDS, ASKS),
        book(1.5, BIDS, ASKS),
        trade(500, 2960, 50, "BID"),
    ] + tail()
    _, res = run(recs)
    assert res[100].reach_kind == "through"
    assert res[100].fills == ()


def test_the_order_lives_for_life_s_not_fifteen_minutes() -> None:
    recs = [
        book(-1, BIDS, ASKS),
        book(1.5, BIDS, ASKS),
        trade(2000, 2960, 500, "ASK"),
    ] + tail()
    _, long = run(recs, life=3600)
    _, short = run(recs, life=900)
    assert long[100].filled == long[100].qty  # filled at 2,000 s
    assert short[100].filled == 0 and short[100].reach_s is None


def test_a_trade_after_expiry_neither_reaches_nor_fills() -> None:
    recs = [
        book(-1, BIDS, ASKS),
        book(1.5, BIDS, ASKS),
        trade(3700, 2960, 500, "ASK"),
    ] + tail()
    _, res = run(recs, life=3600)
    assert res[100].reach_s is None and res[100].fills == ()


def test_join_touch_distance_zero_follows_the_frozen_queue_rule() -> None:
    # same tape as hk 6024's queue test: 100 ahead, 60 + 70 sold at the bid -> 30 fill
    recs = [
        book(-1, BIDS, ASKS),
        book(1.5, BIDS, ASKS),
        trade(5, 2999, 60, "ASK"),
        trade(6, 2999, 70, "ASK"),
    ] + tail()
    _, res = run(recs, dist=(0,))
    assert [(f[0], f[1], f[3]) for f in res[0].fills] == [(6.0, Decimal(30), "queue")]


def test_a_gap_inside_the_life_flags_the_episode_and_aggregate_drops_it() -> None:
    recs = [book(-1, BIDS, ASKS), book(1.5, BIDS, ASKS), marker(100, "gap")] + tail(200)
    _, res = run(recs)
    assert "gap" in res[0].flags
    rows = L.aggregate(list(res.values()), [], life_s=3600, slip_bp=Decimal(0))
    zero = next(r for r in rows if r["dist_bp"] == 0)
    assert (
        zero["episodes_total"] == 1
        and zero["episodes_used"] == 0
        and zero["excluded"] == 1
    )


def test_order_life_restores_the_frozen_constant_even_on_error() -> None:
    before = frozen.ORDER_LIFE_S
    with pytest.raises(RuntimeError), L.order_life(7200):
        assert frozen.ORDER_LIFE_S == 7200
        raise RuntimeError
    assert frozen.ORDER_LIFE_S == before == 900


def _bars(start: datetime, closes_lows: list[tuple[str, str]]) -> list[Bar]:
    out = []
    for i, (close, low) in enumerate(closes_lows):
        c, lo = Decimal(close), Decimal(low)
        out.append(
            Bar(
                open_utc=start + timedelta(minutes=i),
                open=c,
                high=c,
                low=lo,
                close=c,
                volume=Decimal(1),
                quote_volume=Decimal(1),
                last_tick_stored_ms=None,
            )
        )
    return out


def test_after_fill_return_and_worst_drop_are_computed_from_the_next_minute() -> None:
    fill = datetime(2026, 11, 17, 0, 10, 30, tzinfo=UTC)
    # bars start at 00:11; the exit bar is the last one closed by fill + 1h = 01:10:30,
    # i.e. the 01:09 bar (closes 01:10:00): 59 bars
    series = [("100", "100")] * 58 + [("95", "90")]
    bars = {
        b.open_utc: b for b in _bars(datetime(2026, 11, 17, 0, 11, tzinfo=UTC), series)
    }
    res = L.after_fill(bars, fill, Decimal("100"), horizons_h=(1,))
    assert res["h1"]["gross"] == Decimal("95") / 100 - 1
    assert res["h1"]["worst_drop"] == Decimal("90") / 100 - 1


def test_after_fill_is_none_when_a_bar_is_missing() -> None:
    fill = datetime(2026, 11, 17, 0, 10, 30, tzinfo=UTC)
    series = [("100", "100")] * 58 + [("95", "90")]
    bars = {
        b.open_utc: b for b in _bars(datetime(2026, 11, 17, 0, 11, tzinfo=UTC), series)
    }
    del bars[datetime(2026, 11, 17, 0, 40, tzinfo=UTC)]
    assert L.after_fill(bars, fill, Decimal("100"), horizons_h=(1,))["h1"] is None


def test_aggregate_counts_reach_fill_and_partial() -> None:
    tau = at(0)

    def r(bp, reach, min_px, fills, qty="10"):
        return L.EpisodeResult(
            tau=tau,
            bp=bp,
            limit=Decimal("100"),
            qty=Decimal(qty),
            bid_at_tau=Decimal("101"),
            ask_at_tau=Decimal("102"),
            queue_ahead=None,
            reach_s=reach,
            min_trade_px=Decimal(min_px) if min_px else None,
            fills=tuple(fills),
            flags=frozenset(),
        )

    full = (5.0, Decimal(10), Decimal(100), "through")
    part = (7.0, Decimal(4), Decimal(100), "through")
    results = [
        r(50, 5.0, "99", [full]),  # through, full
        r(50, 7.0, "99", [part]),  # through, partial
        r(50, 9.0, "100", []),  # touch only, no fill
        r(50, None, None, []),  # never reached
    ]
    row = next(
        x
        for x in L.aggregate(results, [], life_s=3600, slip_bp=Decimal(0))
        if x["dist_bp"] == 50
    )
    assert row["episodes_used"] == 4
    assert row["p_reach"] == 0.75
    assert row["p_fill_any"] == 0.5
    assert row["p_fill_full"] == 0.25
    assert row["p_partial_given_fill"] == 0.5
    assert row["n_reach_through"] == 2 and row["n_reach_touch_only"] == 1
    assert row["p_fill_given_through"] == 1.0
    assert row["p_fill_given_touch_only"] == 0.0
    assert row["mean_filled_fraction"] == pytest.approx((1 + 0.4) / 4)
    assert BASE_S and NS  # fixture constants imported for tau units


def test_reach_is_tracked_after_the_order_is_filled_by_the_queue() -> None:
    # join the best bid (2,999, queue 100); a 200-lot print at 2,999 drains the queue
    # and fills all ~33; a later print at 2,990 is a through-reach that a tracker
    # limited to still-resting orders would miss (kind would read "touch")
    recs = [
        book(-1, BIDS, ASKS),
        book(1.5, BIDS, ASKS),
        trade(300, 2999, 200, "ASK"),
        trade(600, 2990, 1, "BID"),
    ] + tail()
    _, res = run(recs, dist=(0,))
    r = res[0]
    assert r.filled == r.qty and r.fills[0][3] == "queue"
    assert r.min_trade_px == Decimal(2990)
    assert r.reach_kind == "through"


def test_reach_is_tracked_for_an_order_filled_on_arrival() -> None:
    # a limit above the best ask is swept by the taker rule at arrival, so the frozen
    # replay never rests it; a later lower print must still count as reach
    recs = [
        book(-1, BIDS, ASKS),
        book(1.5, BIDS, ASKS),
        trade(300, 2990, 1, "BID"),
    ] + tail()
    with L.order_life(3600):
        rp = L.LevelReplay("KRW-XRP", [at(0)], size_krw=SIZE, dist_bp=(0,))
        orig = rp._open

        def open_high(ep, b):  # noqa: ANN001
            orig(ep, b)
            ep.orders[0].limit = Decimal(3010)

        rp._open = open_high  # type: ignore[method-assign]
        for line in lines(recs):
            rp.feed(decode_line(line))
        rp.finish()
    o = rp.episodes[0].orders[0]
    assert o.fills and o.fills[0].source == "taker"
    assert id(o) in rp.reach
    assert rp.low[id(o)] == Decimal(2990)
