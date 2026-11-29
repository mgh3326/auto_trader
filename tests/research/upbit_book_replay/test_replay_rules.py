"""Fill rules of the replay on synthetic tapes (PREREG.md §3)."""

from __future__ import annotations

from decimal import Decimal

from research.upbit_book_replay.records import decode_line
from research.upbit_book_replay.replay import MarketReplay
from tests.research.upbit_book_replay.fixture import (
    ASKS,
    BIDS,
    at,
    book,
    lines,
    marker,
    trade,
)


def run(
    records,
    strategies=("join_touch",),
    side="buy",
    taus=(0,),
    parity=False,
    size=100_000,
):
    rp = MarketReplay(
        "KRW-XRP",
        [at(t) for t in taus],
        strategies=strategies,
        sizes_krw=(size,),
        sides=(side,),
        execsim_parity=parity,
    )
    for line in lines(records):
        rp.feed(decode_line(line))
    rp.finish()
    return rp


def tail(start=40, end=2000):
    return [book(s, BIDS, ASKS) for s in range(start, end, 30)]


def fills(ep):
    return [((f.at - at(0)) / 1e9, f.qty, f.price, f.source) for f in ep.fills()]


def test_touch_is_never_a_fill() -> None:
    # The ask drops to our resting bid and a buyer-initiated trade prints at
    # our price: neither is a fill.
    recs = [book(-1, BIDS, ASKS), book(1.5, BIDS, ASKS)]
    recs += [
        book(
            10,
            [(2998, 100), (2997, 100), (2996, 100)],
            [(2999, 5), (3000, 100), (3001, 100)],
        )
    ]
    recs += [trade(11, 2999, 50, "BID")] + tail()
    (ep,) = run(recs).episodes
    assert ep.fills() == []
    assert ep.orders[0].touched


def test_queue_ahead_drains_before_a_fill() -> None:
    # Joined at 2,999 behind 100 displayed: 60 then 70 sold into the bid; only
    # the 30 beyond the queue fill us.
    recs = [
        book(-1, BIDS, ASKS),
        book(1.5, BIDS, ASKS),
        trade(5, 2999, 60, "ASK"),
        trade(6, 2999, 70, "ASK"),
    ] + tail()
    (ep,) = run(recs).episodes
    assert fills(ep) == [(6.0, Decimal(30), Decimal("2999.0"), "queue")]


def test_queue_rule_off_needs_a_trade_through() -> None:
    recs = [
        book(-1, BIDS, ASKS),
        book(1.5, BIDS, ASKS),
        trade(5, 2999, 500, "ASK"),
        trade(7, 2998, 4, "ASK"),
    ] + tail()
    (ep,) = run(recs, parity=True).episodes
    assert fills(ep) == [(7.0, Decimal(4), Decimal("2999.0"), "through")]


def test_inside_tick_is_first_in_a_new_level() -> None:
    recs = [
        book(-1, BIDS, ASKS),
        book(1.5, BIDS, ASKS),
        trade(5, 3000, 8, "ASK"),
    ] + tail()
    (ep,) = run(recs, strategies=("inside_tick",)).episodes
    assert ep.orders[0].limit == 3000 and ep.orders[0].queue_ahead == 0
    assert fills(ep) == [(5.0, Decimal(8), Decimal(3000), "queue")]


def test_inside_tick_falls_back_to_join_on_a_one_tick_spread() -> None:
    tight = [(3000, 100), (3001, 100), (3002, 100)]
    recs = [book(-1, BIDS, tight), book(1.5, BIDS, tight)] + [
        book(s, BIDS, tight) for s in range(40, 2000, 30)
    ]
    (ep,) = run(recs, strategies=("inside_tick",)).episodes
    assert ep.inside_fallback and ep.orders[0].limit == 2999


def test_taker_sweeps_the_arrival_frame_only() -> None:
    # A trade before arrival does not fill; arrival at the first frame >= 1 s.
    thin = [(3001, 10), (3002, 100), (3003, 100)]
    recs = [
        book(-1, BIDS, thin),
        trade(0.5, 2990, 999, "ASK"),
        book(0.9, BIDS, thin),
        book(1.0, BIDS, thin),
    ] + tail()
    (ep,) = run(recs, strategies=("taker_now",)).episodes
    assert fills(ep)[0] == (1.0, Decimal(10), Decimal("3001.0"), "taker")
    assert ep.orders[0].arrived == at(1.0)


def test_wait_then_cross_crosses_at_the_book_after_the_wait() -> None:
    moved = [(3005, 100), (3006, 100), (3007, 100)]
    bids2 = [(3003, 100), (3002, 100), (3001, 100)]
    recs = [
        book(-1, BIDS, ASKS),
        book(1.5, BIDS, ASKS),
        book(59.5, bids2, moved),
        book(61.0, bids2, moved),
    ] + [book(s, bids2, moved) for s in range(90, 2000, 30)]
    (ep,) = run(recs, strategies=("wait_then_cross",)).episodes
    passive, cross = ep.orders
    assert passive.fills == [] and cross.limit == 3005
    assert cross.due == at(61) and fills(ep) == [
        (61.0, ep.qty, Decimal("3005.0"), "taker")
    ]


def test_nothing_fills_at_expiry_and_stale_or_gap_decisions_are_invalid() -> None:
    recs = (
        [book(-1, BIDS, ASKS), book(1.5, BIDS, ASKS)]
        + tail(40, 900)
        + [trade(900, 2990, 999, "ASK")]
        + tail(905, 2500)
    )
    (ep,) = run(recs).episodes
    assert ep.fills() == []
    stale = run([book(-3, BIDS, ASKS)] + tail(), taus=(0,))
    assert stale.decisions[0].reason == "stale_book" and stale.episodes == []
    gapped = run([book(-1, BIDS, ASKS), marker(-0.5, "gap")] + tail())
    assert gapped.decisions[0].reason == "in_gap"


def test_gap_and_rewind_flag_live_episodes() -> None:
    recs = [
        book(-1, BIDS, ASKS),
        book(1.5, BIDS, ASKS),
        marker(100, "gap"),
        marker(101, "connected"),
    ] + tail(110)
    (ep,) = run(recs).episodes
    assert "gap" in ep.flags
    recs = [
        book(-1, BIDS, ASKS),
        book(1.5, BIDS, ASKS),
        book(50, BIDS, ASKS),
        book(49, BIDS, ASKS),
    ] + tail(60)
    rp = run(recs)
    assert rp.counts["clock_rewind"] == 1 and "clock_rewind" in rp.episodes[0].flags


def test_episode_is_unfinished_when_the_recording_ends() -> None:
    (ep,) = run(
        [book(-1, BIDS, ASKS), book(1.5, BIDS, ASKS), book(100, BIDS, ASKS)]
    ).episodes
    assert "unfinished" in ep.flags


def test_snapshot_and_duplicate_trades_are_dropped() -> None:
    dup = trade(7, 2998, 3, "ASK")
    recs = [
        book(-1, BIDS, ASKS),
        book(1.5, BIDS, ASKS),
        trade(5, 2998, 9, "ASK", stream="SNAPSHOT"),
        dup,
        dict(dup),
    ] + tail()
    rp = run(recs)
    assert rp.counts["snapshot_trades"] == 1 and rp.counts["duplicate_trades"] == 1
    assert fills(rp.episodes[0]) == [(7.0, Decimal(3), Decimal("2999.0"), "through")]


def test_a_gap_marker_behind_the_last_record_still_opens_a_gap() -> None:
    recs = [
        book(-1, BIDS, ASKS),
        book(1.5, BIDS, ASKS),
        book(200, BIDS, ASKS),
        marker(150, "gap"),
    ]
    rp = run(recs + [book(s, BIDS, ASKS) for s in range(230, 2000, 30)])
    assert rp.counts["clock_rewind"] == 0 and rp.counts["gaps"] == 1
    assert "gap" in rp.episodes[0].flags


def test_a_same_side_print_through_the_limit_is_not_a_second_fill() -> None:
    # The taker takes 3,000x10 and 3,001x10 on arrival; a buyer lifting the
    # 3,000 ask it already took must not fill it again.
    arrival = [(3000, 10), (3001, 10), (3003, 100)]
    recs = [
        book(-1, BIDS, ASKS),
        book(1.5, BIDS, arrival),
        trade(2, 3000, 10, "BID"),
    ] + tail()
    (ep,) = run(recs, strategies=("taker_now",)).episodes
    assert [s for *_, s in fills(ep)] == ["taker", "taker"]
    (par,) = run(recs, strategies=("taker_now",), parity=True).episodes
    assert [s for *_, s in fills(par)] == ["taker", "taker", "through"]


def test_a_restart_without_a_gap_record_excludes_live_episodes() -> None:
    recs = [
        book(-1, BIDS, ASKS),
        book(1.5, BIDS, ASKS),
        book(5, BIDS, ASKS),
        marker(400, "connected"),
    ] + tail(401)
    rp = run(recs)
    assert rp.counts["unmarked_restarts"] == 1 and "gap" in rp.episodes[0].flags


def test_a_gap_at_the_expiry_instant_does_not_exclude() -> None:
    recs = (
        [book(-1, BIDS, ASKS), book(1.5, BIDS, ASKS)]
        + tail(40, 900)
        + [marker(900, "gap"), marker(901, "connected")]
        + tail(905)
    )
    (ep,) = run(recs, strategies=("taker_now",)).episodes
    assert "gap" not in ep.flags
