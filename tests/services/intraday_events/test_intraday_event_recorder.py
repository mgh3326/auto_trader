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
        eligibility={"005930": [(at(9, 2, 3), None)]},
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


def test_close_basis_requires_same_share_count():
    from app.services.intraday_events.inputs import verified_previous_closes

    rows = [
        {
            "symbol": "split",
            "close_price": Decimal(100),
            "prior_shares": 100,
            "current_shares": 200,
        },
        {
            "symbol": "unknown",
            "close_price": Decimal(100),
            "prior_shares": 100,
            "current_shares": None,
        },
        {
            "symbol": "stable",
            "close_price": Decimal(100),
            "prior_shares": 100,
            "current_shares": 100,
        },
    ]
    assert verified_previous_closes(rows) == {"stable": Decimal(100)}
    events, _ = price_events(
        [bar("split", at(9, 1), 50, opening=50)],
        verified_previous_closes(rows),
        at(10, 0),
        POLICY,
        comparison_closes={"split": Decimal(100)},
    )
    (event,) = events
    assert event.reason == "basis_unproven"
    assert event.payload["change_vs_previous_krx_close"] == Decimal(-50)
    assert event.payload["returns"]["previous_close"] is None


def test_membership_intervals_survive_edits_and_end_at_removal():
    from app.services.intraday_events.recorder import membership_intervals

    original = {"symbol": "005930", "known_at": at(9, 0), "active": True}
    rows = [
        original,
        original | {"known_at": at(9, 30)},
        original | {"known_at": at(10, 0), "active": False},
    ]
    assert membership_intervals(rows) == {"005930": [(at(9, 0), at(10, 0))]}
    events, _ = price_events(
        [
            bar("005930", at(9, 0), 100),
            bar("005930", at(9, 5), 103),
            bar("005930", at(10, 1), 105),
        ],
        {"005930": Decimal(100)},
        at(11, 0),
        POLICY,
        eligibility=membership_intervals(rows),
    )
    assert [(event.event_time, event.reason) for event in events] == [
        (at(9, 5), None),
        (at(10, 1), "membership_unproven_at_receipt"),
    ]


def test_suppression_does_not_reserve_canonical_event_and_range_keeps_parent():
    from app.services.intraday_events.recorder import select_price_events

    bars = [
        bar("005930", at(9, 0), 100),
        bar("005930", at(9, 5), 103),
        bar("005930", at(9, 15), 105),
    ]
    previous = {"005930": Decimal(100)}
    suppressed, _ = price_events(bars[1:2], {}, at(9, 7), POLICY)
    assert select_price_events(suppressed, [], at(9, 0), at(9, 10)) == []
    events, revisions = price_events(bars, previous, at(9, 20), POLICY)
    assert suppressed[0].event_id == events[0].event_id
    assert select_price_events(events, revisions, at(9, 10), at(9, 20)) == [events[0]]


def test_in_range_evaluations_count_eligible_non_crossings():
    outcomes = []
    bars = [bar("005930", at(9, 0), 100), bar("005930", at(9, 1), 101)]
    events, _ = price_events(
        bars,
        {"005930": Decimal(100)},
        at(10, 0),
        POLICY,
        evaluations=outcomes,
    )
    assert events == []
    assert outcomes == [
        ("005930", at(9, 0), "below_threshold"),
        ("005930", at(9, 1), "below_threshold"),
    ]


def test_news_relation_and_content_clocks_are_independent():
    from app.services.intraday_events.inputs import news_verification

    row = {
        "source": "kr_symbol_universe_name",
        "symbol": "005930",
        "created_at": at(9, 3).replace(tzinfo=None),
        "revised_at": at(9, 30),
        "relation_evidence": {
            "kind": "title_or_summary_name_match",
            "matched_term": "삼성전자",
            "verified_at": at(9, 3).isoformat(),
        },
        "title": "삼성전자 실적",
        "summary": None,
    }
    assert news_verification(row, at(10, 0), {"005930"}) == (True, at(9, 30))
    assert news_verification(row, at(9, 15), {"005930"}) == (False, None)
    assert news_verification(row | {"revised_at": None}, at(10, 0), {"005930"}) == (
        True,
        at(9, 3),
    )
    assert news_verification(
        row
        | {
            "revised_at": None,
            "relation_evidence": {
                "kind": "title_or_summary_name_match",
                "matched_term": "삼성전자",
            },
        },
        at(10, 0),
        {"005930"},
    ) == (True, None)
    assert news_verification(
        row
        | {
            "relation_evidence": {
                "kind": "provider_candidate",
                "judgment_state": "pending",
            }
        },
        at(10, 0),
        {"005930"},
    ) == (False, None)


def test_krx_session_open_crosses_without_verified_previous_close():
    events, _ = price_events(
        [bar("005930", at(9, 0), 105)],
        {},
        at(9, 2),
        POLICY,
        comparison_closes={"005930": Decimal(200)},
    )
    (event,) = events
    assert event.outcome == "recorded"
    assert event.payload["returns"] == {
        "session_open": Decimal(5),
        "previous_close": None,
    }


def test_fresh_below_threshold_bar_rearms_during_membership_gap():
    bars = [
        bar("123456", at(9, minute), close)
        for minute, close in enumerate([100, 103, 101, 103])
    ]
    events, _ = price_events(
        bars,
        {"123456": Decimal(100)},
        at(10, 0),
        POLICY,
        eligibility={"123456": [(at(9, 0), at(9, 3)), (at(9, 4), None)]},
    )
    assert [(event.event_time, event.outcome) for event in events] == [
        (at(9, 1), "recorded"),
        (at(9, 2), "suppressed"),
        (at(9, 3), "recorded"),
    ]


def test_membership_receipt_cutoff_cannot_include_next_day_pick():
    from app.services.intraday_events.recorder import membership_cutoff

    assert membership_cutoff(at(9, 15), at(10, 0) + timedelta(days=2), POLICY) == at(
        9, 18
    )
    assert membership_cutoff(at(9, 15), at(9, 16), POLICY) == at(9, 16)


def test_news_correction_revalidates_longest_name_and_retracts_previous_link():
    import asyncio
    from unittest.mock import AsyncMock, Mock, patch

    from app.services.intraday_events.inputs import news_events
    from app.services.intraday_events.store import retract_evidence

    row = {
        "id": 1,
        "url": "fixture:article",
        "title": "한화",
        "summary": None,
        "symbol": "000880",
        "published_at": at(9, 5),
        "published_precision": "minute",
        "first_received_at": at(9, 6),
        "relation_type": "direct",
        "revised_at": None,
        "relation_evidence": {
            "kind": "title_or_summary_name_match",
            "matched_term": "한화",
        },
    }
    universe = [("000880", "한화"), ("042660", "한화오션")]
    (initial,) = news_events([row], "fixture", at(9, 10), universe)
    assert initial.reason is None
    (corrected,) = news_events(
        [row | {"title": "한화오션", "revised_at": at(9, 30)}],
        "fixture",
        at(10, 0),
        universe,
    )
    assert corrected.event_id == initial.event_id
    assert corrected.reason == "news_relation_retracted"

    result = Mock()
    result.mappings.return_value.one_or_none.side_effect = [
        {
            "sequence": 2,
            "operation": "evidence_linked",
            "payload": {"evidence": initial.payload},
        },
        {"sequence": 3, "operation": "evidence_retracted"},
    ]
    db = Mock(execute=AsyncMock(return_value=result))
    price_id = identity("fixture price")
    with patch(
        "app.services.intraday_events.store.append_revision", new_callable=AsyncMock
    ) as append:
        asyncio.run(retract_evidence(db, price_id, corrected))
        asyncio.run(retract_evidence(db, price_id, corrected))
        append.assert_awaited_once()
        revision = append.await_args.args[1]
        assert revision.operation == "evidence_retracted"
        assert revision.ref == str(initial.event_id)
        assert revision.payload["retracted_sequence"] == 2


def test_escalation_bar_correction_is_recorded_on_parent():
    from dataclasses import replace

    opening = bar("005930", at(9, 0), 100)
    watch = bar("005930", at(9, 1), 103)
    alert = replace(
        bar("005930", at(9, 2), 105),
        correction={
            "revised_at": at(9, 5),
            "revised_close": Decimal(102),
        },
    )
    (event,), revisions = price_events(
        [opening, watch, alert],
        {"005930": Decimal(100)},
        at(9, 10),
        POLICY,
    )
    threshold, correction = revisions
    assert threshold.operation == "alert_threshold"
    assert correction.event_id == event.event_id
    assert correction.operation == "source_correction"
    assert correction.ref == alert.source_id
    assert correction.payload["crossing_time"] == alert.start
    assert correction.payload["revised_close"] == Decimal(102)


def test_revenue_clock_limits_disclosure_link_availability():
    (price,), _ = price_events(
        [bar("005930", at(9, 0), 103)],
        {"005930": Decimal(100)},
        at(9, 10),
        POLICY,
    )
    evidence = Event(
        identity("filing"),
        price.symbol,
        None,
        None,
        "disclosure",
        at(9, 1),
        DAY,
        "minute",
        at(9, 2),
        at(10, 0),
        "direct",
        {
            "verified_at": at(9, 2),
            "annual_revenue_krw": Decimal(1000),
            "annual_revenue_version_available_at": at(9, 30),
        },
    )
    revision = attach_evidence(price, evidence, at(15, 30) - timedelta(days=1), POLICY)
    assert revision is not None
    assert revision.payload["availability"] == "after_detection"


def test_news_retraction_requires_pinned_dictionary_and_lost_match():
    from app.services.intraday_events.store import news_match_invalidated

    previous = {
        "name_dictionary": [["000880", "한화"], ["042660", "한화오션"]],
        "matcher_version": "kr-full-name-v1",
        "matched_text_digest": "earlier-content",
    }
    assert not news_match_invalidated(previous, "000880", "한화의 수정 기사")
    assert news_match_invalidated(previous, "000880", "한화오션의 수정 기사")
    assert not news_match_invalidated({}, "000880", "한화오션의 수정 기사")


def test_delayed_nxt_opener_can_supply_basis_but_cannot_trigger():
    opener = bar("278470", at(15, 40), 105, venue="NTX", session="NXT_POST", delay=241)
    before_basis = bar("278470", at(15, 41), 105, venue="NTX", session="NXT_POST")
    fresh = bar("278470", at(15, 45), 105, venue="NTX", session="NXT_POST")
    events, _ = price_events([opener, before_basis, fresh], {}, at(15, 50), POLICY)
    assert [(event.event_time, event.outcome) for event in events] == [
        (at(15, 40), "suppressed"),
        (at(15, 41), "suppressed"),
        (at(15, 45), "recorded"),
    ]
    assert events[2].payload["session_open"] == Decimal(100)


def test_revenue_batch_start_does_not_prove_version_availability():
    (price,), _ = price_events(
        [bar("005930", at(9, 0), 103)],
        {"005930": Decimal(100)},
        at(9, 15),
        POLICY,
    )
    filing = Event(
        identity("filing with revenue"),
        price.symbol,
        None,
        None,
        "disclosure",
        at(9, 1),
        DAY,
        "minute",
        at(9, 2),
        at(10, 0),
        "direct",
        {
            "verified_at": at(9, 2),
            "annual_revenue_krw": Decimal(1000),
            "annual_revenue_collected_at": at(9, 0),
        },
    )
    revision = attach_evidence(price, filing, at(15, 30) - timedelta(days=1), POLICY)
    assert revision is not None
    assert revision.payload["availability"] == "unknown"


def test_known_late_evidence_clock_takes_precedence_over_unknown_revenue_version():
    (price,), _ = price_events(
        [bar("005930", at(9, 0), 103)],
        {"005930": Decimal(100)},
        at(9, 15),
        POLICY,
    )
    for received, verified in ((at(9, 30), at(9, 30)), (at(9, 2), at(9, 30))):
        filing = Event(
            identity("filing with unknown denominator version"),
            price.symbol,
            None,
            None,
            "disclosure",
            at(9, 1),
            DAY,
            "minute",
            received,
            at(10, 0),
            "direct",
            {
                "verified_at": verified,
                "annual_revenue_krw": Decimal(1000),
            },
        )
        revision = attach_evidence(
            price,
            filing,
            at(15, 30) - timedelta(days=1),
            POLICY,
        )
        assert revision is not None
        assert revision.payload["availability"] == "after_detection"


def test_disclosure_reingest_bookkeeping_cannot_prove_late_content():
    (price,), _ = price_events(
        [bar("005930", at(9, 0), 103)],
        {"005930": Decimal(100)},
        at(9, 15),
        POLICY,
    )
    row = {
        "source": "dart",
        "id": 1,
        "source_event_id": "fixture",
        "symbol": price.symbol,
        "title": "단일판매 공급계약",
        "category": "disclosure",
        "event_date": DAY,
        "published_at": None,
        "published_precision": "date",
        "backfilled": False,
        "first_received_at": at(9, 5),
        "created_at": at(9, 5),
        "updated_at": at(9, 30),
        "raw_payload_json": {"contract_amount_krw": "125"},
        "revenue": Decimal(1000),
        "revenue_id": 7,
    }

    def availability(disclosure):
        (filing,) = disclosure_events([disclosure], "fixture", at(10, 0))
        revision = attach_evidence(
            price, filing, at(15, 30) - timedelta(days=1), POLICY
        )
        assert revision is not None
        return revision.payload["availability"]

    assert availability(row) == "unknown"
    assert availability(row | {"revenue": None}) == "unknown"
    assert availability(row | {"revised_at": at(9, 30)}) == "after_detection"
