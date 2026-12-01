from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from app.services.intraday_events.detect import (
    KST,
    Bar,
    Event,
    Policy,
    attach_evidence,
    identity,
    price_events,
)
from app.services.intraday_events.inputs import disclosure_events, with_book
from app.services.kr_session_replay.model import Quote, QuoteTape

POLICY = Policy.load(Path("config/intraday_events_v1.toml"))
DAY = date(2026, 11, 26)


def at(hour, minute, second=0):
    return datetime(2026, 11, 26, hour, minute, second, tzinfo=KST)


def bar(
    symbol,
    at_time,
    close,
    *,
    venue="KRX",
    session="KRX_REGULAR",
    opening=100,
    delay=2,
    volume=100,
    backfill=False,
):
    return Bar(
        symbol,
        venue,
        session,
        at_time,
        None if delay is None else at_time + timedelta(minutes=1, seconds=delay),
        "fixture",
        f"{symbol}/{venue}/{at_time.isoformat()}",
        Decimal(opening),
        Decimal(close),
        Decimal(volume),
        Decimal(close * volume),
        backfill,
    )


def test_same_direction_rearms_below_watch_and_escalates_by_revision():
    bars = [
        bar("005930", at(9, minute), close)
        for minute, close in enumerate([100, 103, 104, 105, 103, 102, 95, 97, 100, 105])
    ]
    events, revisions = price_events(bars, {"005930": Decimal(100)}, at(10, 0), POLICY)
    assert [event.event_time for event in events] == [at(9, 1), at(9, 6), at(9, 9)]
    assert [event.payload["directions"] for event in events] == [[1], [-1], [1]]
    assert [(r.event_id, r.payload["crossing_time"]) for r in revisions] == [
        (events[0].event_id, at(9, 3))
    ]
    retry, _ = price_events(bars, {"005930": Decimal(100)}, at(11, 0), POLICY)
    assert [event.event_id for event in retry] == [event.event_id for event in events]


def test_dongsung_finctec_replay_preserves_unknown_clocks_and_first_event():
    bars = [
        bar("033500", at(14, 49), 11090, delay=None),
        bar("033500", at(14, 50), 11480, delay=None, volume=25312),
    ]
    events, revisions = price_events(
        bars,
        {},
        at(15, 0),
        POLICY,
        scope="fixture-033500",
        replay_prior_minute=True,
    )
    assert len(events) == 1
    assert not revisions
    event = events[0]
    assert event.event_time == at(14, 50)
    assert event.first_received_at is None
    assert event.payload["status"] == "cause_unknown"
    assert event.payload["returns"]["prior_minute_close"].quantize(
        Decimal("0.0000001")
    ) == Decimal("3.5166817")
    disclosure = Event(
        identity("fixture-filing"),
        "033500",
        None,
        None,
        "disclosure",
        None,
        DAY,
        "date",
        None,
        at(15, 0),
        "direct",
        {"title": "50억 원 자기주식 취득 신탁계약"},
    )
    news = Event(
        identity("fixture-article"),
        "033500",
        None,
        None,
        "news",
        at(14, 59),
        DAY,
        "minute",
        None,
        at(15, 0),
        "direct",
        {"title": "fixture news"},
    )
    attached = [
        attach_evidence(event, item, at(15, 30) - timedelta(days=1), POLICY)
        for item in (disclosure, news)
    ]
    assert all(item is not None for item in attached)
    assert len({item.ref for item in attached if item}) == 2
    assert {item.payload["availability"] for item in attached if item} == {"unknown"}


def test_apr_venues_distinct_and_late_nxt_bar_comparison_only():
    bars = [
        bar("278470", at(9, 0), 290000, opening=290000),
        bar("278470", at(15, 29), 298500, opening=298500),
        bar(
            "278470",
            at(15, 40),
            300000,
            venue="NTX",
            session="NXT_POST",
            opening=300000,
        ),
        bar("278470", at(16, 40), 311000, venue="NTX", session="NXT_POST", delay=438),
        bar("278470", at(16, 42), 311000, venue="NTX", session="NXT_POST"),
        bar("278470", at(17, 8), 343000, venue="NTX", session="NXT_POST"),
    ]
    events, revisions = price_events(
        bars, {"278470": Decimal(280000)}, at(18, 0), POLICY
    )
    assert [(e.venue, e.event_time, e.outcome) for e in events] == [
        ("KRX", at(9, 0), "recorded"),
        ("NXT", at(16, 40), "suppressed"),
        ("NXT", at(16, 42), "recorded"),
    ]
    nxt = events[-1]
    assert nxt.payload["previous_krx_close"] == Decimal(280000)
    assert nxt.payload["session_open"] == Decimal(300000)
    assert set(nxt.payload["returns"]) == {"session_open"}
    (nxt_revision,) = [
        revision for revision in revisions if revision.event_id == nxt.event_id
    ]
    assert nxt_revision.payload["crossing_time"] == at(17, 8)


def test_unknown_and_backfilled_bars_do_not_detect_or_rearm():
    bars = [
        bar("005930", at(9, 0), 103),
        bar("005930", at(9, 1), 100, backfill=True),
        bar("005930", at(9, 2), 104),
        bar("005930", at(9, 3), 105, venue="TOSS_INTEGRATED"),
    ]
    events, revisions = price_events(bars, {"005930": Decimal(100)}, at(10, 0), POLICY)
    assert not revisions
    assert [event.reason for event in events] == [
        None,
        "backfill_or_receipt_unproven_or_late",
        "unknown_venue_or_session",
    ]
    assert events[1].first_received_at is None


def test_disclosure_receipt_dedup_and_size():
    base = {
        "symbol": "033500",
        "title": "[기재정정]단일판매ㆍ공급계약체결",
        "category": "disclosure",
        "event_date": DAY,
        "published_at": None,
        "published_precision": "date",
        "first_received_at": None,
        "backfilled": False,
        "revenue": Decimal(1000),
        "revenue_id": 7,
        "raw_payload_json": {
            "contract_amount_krw": "125",
            "dart_rcept_no": "fixture-receipt",
        },
    }
    observations = [
        base | {"id": 1, "source": "dart", "source_event_id": "fixture-receipt"},
        base
        | {"id": 2, "source": "naver_disclosure", "source_event_id": "fixture-naver"},
    ]
    (event,) = disclosure_events(observations, "fixture", at(15, 0))
    assert event.event_time is None
    assert event.payload["time_unconfirmed"]
    assert event.payload["filing_kind"] == "amended"
    assert event.payload["category"] == "order_win"
    assert event.payload["contract_pct_annual_revenue"] == Decimal("12.5")
    assert len(event.payload["source_ids"]) == 2


def test_book_age_and_reconnect():
    events, _ = price_events(
        [
            bar("278470", at(15, 40), 103, venue="NTX", session="NXT_POST"),
        ],
        {},
        at(16, 0),
        POLICY,
    )
    (event,) = events
    instant = at(15, 41, 2)
    tape = QuoteTape(
        "available",
        None,
        quotes=(Quote(instant - timedelta(seconds=5), "NXT", (), ()),),
        covered_until=instant,
    )
    assert with_book(event, tape, 5).payload["book_freshness"] == "fresh"
    assert with_book(event, tape, 4).payload["book_freshness"] == "stale"
    broken = QuoteTape(
        "available", None, tape.quotes, resyncs=(instant,), covered_until=instant
    )
    assert with_book(event, broken, 5).payload["book_freshness"] == "unavailable"


def test_unknown_membership_does_not_consume_later_eligible_crossing():
    bars = [
        bar("005930", at(9, 0), 100),
        bar("005930", at(9, 1), 103),
        bar("005930", at(9, 2), 104),
    ]
    events, _ = price_events(
        bars,
        {"005930": Decimal(100)},
        at(10, 0),
        POLICY,
        eligible_at={"005930": at(9, 2, 3)},
    )
    assert events[0].reason == "membership_unproven_at_receipt"
    assert events[1].reason == "membership_unproven_at_receipt"
    assert events[2].reason is None
    assert events[2].payload["first_crossing_time"] == at(9, 2)


def test_late_direct_evidence_links_but_sector_evidence_does_not():
    from dataclasses import replace

    events, _ = price_events(
        [bar("005930", at(9, 0), 103)],
        {"005930": Decimal(100)},
        at(9, 1, 3),
        POLICY,
    )
    (price,) = events
    item = Event(
        identity("late fixture"),
        price.symbol,
        None,
        None,
        "news",
        at(10, 2),
        DAY,
        "minute",
        at(10, 3),
        at(10, 4),
        "direct",
        {"verified_at": at(10, 4)},
    )
    previous_close_at = at(15, 30) - timedelta(days=1)
    revision = attach_evidence(price, item, previous_close_at, POLICY)
    assert revision is not None
    assert revision.payload["status"] == "linked"
    assert revision.payload["availability"] == "after_detection"
    assert (
        attach_evidence(
            price, replace(item, relation="sector"), previous_close_at, POLICY
        )
        is None
    )


def test_material_bar_correction_keeps_initial_crossing():
    from dataclasses import replace

    source = bar("005930", at(9, 0), 103)
    changed = replace(
        source,
        correction={
            "revised_at": at(9, 2),
            "revised_close": Decimal(102),
        },
    )
    initial, _ = price_events([source], {"005930": Decimal(100)}, at(9, 1, 3), POLICY)
    events, revisions = price_events(
        [changed], {"005930": Decimal(100)}, at(10, 0), POLICY
    )
    assert events[0].event_id == initial[0].event_id
    assert events[0].payload["close"] == Decimal(103)
    (revision,) = revisions
    assert revision.operation == "source_correction"
    assert revision.event_id == events[0].event_id
    assert revision.payload["revised_close"] == Decimal(102)
