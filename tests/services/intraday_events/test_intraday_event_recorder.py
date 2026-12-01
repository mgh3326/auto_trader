from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from app.services.intraday_events.detect import (
    KST,
    Bar,
    Event,
    Policy,
    attach_evidence,
    price_events,
)
from app.services.intraday_events.inputs import disclosure_events, with_book
from app.services.intraday_events.model import identity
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
        {"sequence": 3, "operation": "evidence_retracted", "payload": {}},
    ]
    db = Mock(execute=AsyncMock(return_value=result))
    price_id = identity("fixture price")
    with patch(
        "app.services.intraday_events.store.append_revision", new_callable=AsyncMock
    ) as append:
        asyncio.run(
            retract_evidence(
                db,
                price_id,
                str(corrected.event_id),
                corrected.symbol,
                corrected.payload["matched_text"],
                corrected.payload["content_revised_at"],
            )
        )
        asyncio.run(
            retract_evidence(
                db,
                price_id,
                str(corrected.event_id),
                corrected.symbol,
                corrected.payload["matched_text"],
                corrected.payload["content_revised_at"],
            )
        )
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


def test_late_krx_share_count_keeps_first_crossing():
    bars = [
        bar("005930", at(9, 0), 107, opening=107),
        bar("005930", at(9, 5), 111, opening=107),
    ]
    comparison = {"005930": (Decimal(100), at(8, 0))}
    early, _ = price_events(bars, {}, at(9, 10), POLICY, comparison_closes=comparison)
    overlap, _ = price_events(bars, {}, at(9, 20), POLICY, comparison_closes=comparison)
    late, _ = price_events(
        bars,
        {"005930": (Decimal(100), at(9, 0) + timedelta(days=1))},
        at(10, 0) + timedelta(days=1),
        POLICY,
        comparison_closes=comparison,
    )
    assert [event.event_time for event in early] == [at(9, 5)]
    assert (
        [event.event_id for event in early]
        == [event.event_id for event in overlap]
        == [event.event_id for event in late]
    )
    assert early[0].payload == late[0].payload
    known, _ = price_events(
        bars, comparison, at(9, 10), POLICY, comparison_closes=comparison
    )
    assert [event.event_time for event in known] == [at(9, 0)]


def test_partial_minute_membership_removal_and_admission():
    from app.services.intraday_events.recorder import (
        membership_cutoff,
        membership_intervals,
    )

    cutoff = membership_cutoff(at(9, 15, 15), at(10, 0), POLICY)
    assert cutoff == at(9, 19)
    assert membership_cutoff(at(9, 15), at(10, 0), POLICY) == at(9, 18)
    assert membership_cutoff(at(9, 5, 30), at(10, 0), POLICY) == at(9, 9)
    symbol = "005930"
    removal = {"symbol": symbol, "known_at": at(9, 18, 30), "active": False}
    initial = {"symbol": symbol, "known_at": at(8, 0), "active": True}
    opening = bar(symbol, at(9, 0), 100)
    candidate = bar(symbol, at(9, 15), 103, delay=165)
    intervals = membership_intervals(
        [row for row in (initial, removal) if row["known_at"] <= cutoff]
    )
    events, _ = price_events(
        [opening, candidate], {}, at(10, 0), POLICY, eligibility=intervals
    )
    assert events[0].reason == "membership_unproven_at_receipt"
    admitted = {"symbol": symbol, "known_at": at(9, 8, 45), "active": True}
    candidate = bar(symbol, at(9, 5), 103, delay=170)
    events, _ = price_events(
        [opening, candidate],
        {},
        at(10, 0),
        POLICY,
        eligibility=membership_intervals([admitted]),
    )
    assert events[-1].event_time == at(9, 5)
    assert events[-1].outcome == "recorded"


def test_output_shows_price_venue():
    from dataclasses import replace

    from app.services.intraday_events.recorder import _line

    (event,), _ = price_events([bar("005930", at(9, 0), 103)], {}, at(9, 10), POLICY)
    assert _line(event).startswith("005930 (KRX) |")
    assert _line(replace(event, venue="NXT")).startswith("005930 (NXT) |")
    assert _line(replace(event, kind="disclosure", venue=None)).startswith("005930 |")
    assert str(event.event_id) in _line(event)


def test_book_requires_coverage_before_age():
    from dataclasses import replace

    (event,), _ = price_events(
        [bar("278470", at(15, 40), 103, venue="NTX", session="NXT_POST", delay=8)],
        {},
        at(16, 0),
        POLICY,
    )
    moment = at(15, 41, 8)
    tape = QuoteTape(
        "available",
        None,
        (Quote(moment - timedelta(seconds=5), "NXT", (), ()),),
        covered_until=moment,
    )
    assert with_book(event, tape, 5).payload["book_freshness"] == "fresh"
    old = replace(
        tape,
        quotes=(
            replace(
                tape.quotes[0],
                received_at=moment - timedelta(seconds=5, microseconds=1),
            ),
        ),
    )
    assert with_book(event, old, 5).payload["book_freshness"] == "stale"
    for missing in (
        replace(old, covered_until=at(15, 41)),
        replace(old, covered_until=None),
        replace(old, resyncs=(moment,)),
    ):
        assert with_book(event, missing, 5).payload["book_freshness"] == "unavailable"


def test_disclosure_same_receipt_rewrite_keeps_as_of_payload():
    before, after = at(9, 10), at(9, 30)
    base = {
        "id": 1,
        "symbol": "033500",
        "title": "단일판매ㆍ공급계약체결",
        "category": "disclosure",
        "event_date": DAY,
        "published_at": None,
        "published_precision": "date",
        "first_received_at": at(9, 0),
        "backfilled": False,
        "revenue": Decimal(1000),
        "revenue_id": 7,
        "source": "dart",
        "source_event_id": "fixture-ref",
        "raw_payload_json": {
            "contract_amount_krw": "125",
            "dart_rcept_no": "fixture-ref",
        },
    }
    mirror = base | {"id": 2, "source": "naver_disclosure", "source_event_id": "mirror"}
    (original,) = disclosure_events([base, mirror], "fixture", before)
    later = base | {
        "raw_payload_json": {
            "dart_rcept_no": "fixture-ref",
            "contract_amount_krw": "250",
        },
        "revised_at": after,
    }
    (gap,) = disclosure_events(
        [later, mirror | {"revised_at": after}], "fixture", before
    )
    assert gap.event_id == original.event_id
    assert gap.reason == "disclosure_history_gap"
    assert "contract_amount_krw" not in gap.payload
    (updated,) = disclosure_events([later, mirror], "fixture", after)
    assert updated.event_id == original.event_id
    assert updated.payload["contract_amount_krw"] == Decimal(250)
    assert updated.payload["verified_at"] == after
    separate = later | {
        "raw_payload_json": {"dart_rcept_no": "new-ref"},
        "source_event_id": "new-ref",
    }
    assert (
        len(
            {
                event.event_id
                for event in disclosure_events([later, separate], "fixture", after)
            }
        )
        == 2
    )


def test_news_retraction_uses_pinned_match_outside_window():
    from app.services.intraday_events.model import fingerprint
    from app.services.intraday_events.store import news_match_invalidated

    proof = {
        "matcher_version": "kr-full-name-v1",
        "name_dictionary": [
            ["000880", "한화"],
            ["042660", "한화오션"],
            ["000880", "Hanwha"],
            ["042660", "Hanwha Ocean"],
        ],
        "matched_text_digest": fingerprint("Hanwha reported earnings"),
    }
    assert not news_match_invalidated(proof, "000880", "Hanwha reported earnings")
    assert not news_match_invalidated(proof, "000880", "한화 reported earnings")
    assert news_match_invalidated(proof, "000880", "Hanwha Ocean reported earnings")
    assert news_match_invalidated(proof, "000880", "No company mentioned")
    assert not news_match_invalidated({}, "000880", "No company mentioned")


async def _recording_fixture(monkeypatch):
    """Assemble the recorder, replacing only its storage and source boundaries."""
    import json
    from datetime import UTC
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.services.intraday_events import recorder

    store = SimpleNamespace(
        events={},
        revisions={},
        runs=[],
        bars=[],
        verified={},
        comparison={},
        membership=[],
    )
    symbol = "005930"

    async def read_bars(_db, *, day, end, detected, symbols):
        assert day == DAY
        return [
            row
            for row in store.bars
            if row.start < end and row.symbol in symbols and row.received_at <= detected
        ]

    async def universe(_db, day, cutoff):
        assert day == at(0, 0)
        store.cutoff = cutoff
        eligible = recorder.membership_intervals(
            row for row in store.membership if row["known_at"] <= cutoff
        )
        return {symbol: []}, eligible

    async def append_event(_db, _scope, event):
        assert event.event_id not in store.events
        store.events[event.event_id] = event
        return event

    async def append_run(_db, _scope, start, end, detected, coverage):
        payload = json.loads(json.dumps(coverage, default=str))
        store.runs.append((start, end, detected, payload))

    async def append_revision(_db, revision):
        key = (
            revision.event_id,
            revision.operation,
            revision.ref,
            revision.evidence_version,
        )
        store.revisions.setdefault(key, revision)

    async def read_seals(*_):
        return [run[3]["price_seal"] for run in store.runs if "price_seal" in run[3]]

    async def close(_db, _prev, _day, detected):
        return (
            {s: value for s, value in store.verified.items() if value[1] <= detected},
            store.comparison,
        )

    async def run(start, end, detected):
        return await recorder.record_day(
            None, DAY, start, end, detected.astimezone(UTC), POLICY, None
        )

    replacements = {
        "_universe": universe,
        "read_bars": read_bars,
        "read_closes": close,
        "read_seals": read_seals,
        "append_event": append_event,
        "append_run": append_run,
        "append_revision": append_revision,
        "lock_scope": AsyncMock(),
        "read_evidence": AsyncMock(return_value=([], False, [])),
        "price_rows": AsyncMock(side_effect=lambda *_: list(store.events.values())),
    }
    for name, boundary in replacements.items():
        monkeypatch.setattr(recorder, name, boundary)
    store.membership.append({"symbol": symbol, "active": True, "known_at": at(8, 0)})
    return store, run


def test_pending_prefix_seals_once_on_overlapping_retries(monkeypatch):
    import asyncio

    async def exercise():
        store, record = await _recording_fixture(monkeypatch)
        symbol = "005930"
        trigger = bar(symbol, at(9, 1), 103)
        opener = bar(symbol, at(9, 0), 100, delay=220)
        store.bars = [trigger, opener]
        assert await record(at(9, 0), at(9, 3), at(9, 3)) == []
        assert not store.events
        assert store.runs[-1][3]["evaluation_outcomes"][symbol] == {"pending": 1}

        await record(at(9, 0), at(9, 2), at(9, 5))
        (parent,) = store.events.values()
        assert parent.event_time == at(9, 1)
        assert parent.detected_at == at(9, 5)
        assert parent.payload["session_open_first_received_at"] == at(9, 4, 40)

        store.bars.append(bar(symbol, at(9, 6), 105))
        await record(at(9, 4), at(9, 8), at(9, 11))
        await record(at(9, 0), at(9, 8), at(9, 12))
        assert list(store.events.values()) == [parent]
        (promotion,) = store.revisions.values()
        assert promotion.event_id == parent.event_id
        assert promotion.operation == "alert_threshold"

    asyncio.run(exercise())


def test_late_krx_share_count_keeps_original_stored_detection(monkeypatch):
    import asyncio

    async def exercise():
        store, record = await _recording_fixture(monkeypatch)
        symbol = "005930"
        store.bars = [
            bar(symbol, at(9, 0), 107, opening=107),
            bar(symbol, at(9, 5), 111, opening=107),
        ]
        store.comparison = {symbol: (Decimal(100), at(8, 0))}
        await record(at(9, 0), at(9, 7), at(9, 10))
        await record(at(9, 4), at(9, 9), at(9, 12))
        store.verified = {symbol: (Decimal(100), at(9, 0) + timedelta(days=1))}
        await record(at(9, 0), at(9, 10), at(9, 15) + timedelta(days=1))
        (parent,) = store.events.values()
        assert parent.event_time == at(9, 5)
        assert parent.detected_at == at(9, 10)

    asyncio.run(exercise())


def test_partial_minute_uses_same_bound_for_reader_and_fold(monkeypatch):
    import asyncio

    async def exercise():
        store, record = await _recording_fixture(monkeypatch)
        symbol = "005930"
        store.membership.append(
            {"symbol": symbol, "active": False, "known_at": at(9, 18, 30)}
        )
        store.bars = [
            bar(symbol, at(9, 0), 100),
            bar(symbol, at(9, 15), 103, delay=165),
        ]
        await record(at(9, 15), at(9, 15, 15), at(10, 0))
        assert store.cutoff == at(9, 19)
        assert not store.events
        assert store.runs[-1][3]["evaluation_outcomes"][symbol] == {
            "membership_unproven_at_receipt": 1
        }

    asyncio.run(exercise())


def test_disclosure_coverage_reads_filings_and_each_partition_in_one_snapshot(
    monkeypatch,
):
    import asyncio
    from unittest.mock import AsyncMock, Mock

    from app.services.intraday_events import inputs

    async def exercise():
        floor = DAY - timedelta(days=1)
        through = at(0, 0) + timedelta(days=1)
        snapshot = Mock()
        snapshot.mappings.return_value.all.return_value = [
            {"id": None, "covered": False}
        ]
        news = Mock()
        news.mappings.return_value.all.return_value = []
        db = Mock(execute=AsyncMock(side_effect=[snapshot, news]))
        monkeypatch.setattr(
            inputs, "list_active_kr_symbol_names", AsyncMock(return_value=[])
        )
        assert await inputs.read_evidence(
            db,
            "test",
            set(),
            through=through,
            floor=floor,
            day=DAY,
            price_day=DAY,
            detected=through + timedelta(minutes=5),
        ) == ([], False, [])
        statement, params = db.execute.await_args_list[0].args
        sql = str(statement)
        assert "market_event_ingestion_partitions" in sql
        assert "FROM public.market_events e" in sql
        assert "started_at >= LEAST(" in sql
        assert "partition_date + 1" in sql
        assert params["through"] == through
        assert params["coverage_day"] == DAY
        assert params["partition_count"] == 2
        news_sql = str(db.execute.await_args_list[1].args[0])
        assert "public.news_article_related_symbols" in news_sql
        assert "review.intraday_event_revisions" in news_sql
        assert "UNION ALL" in news_sql

    asyncio.run(exercise())


def test_newly_committed_on_time_bar_survives_empty_seal(monkeypatch):
    import asyncio

    async def exercise():
        store, record = await _recording_fixture(monkeypatch)
        await record(at(9, 0), at(9, 1), at(9, 4))
        assert not store.events
        store.bars = [bar("005930", at(9, 0), 103, delay=179)]
        await record(at(9, 0), at(9, 1), at(9, 5))
        (parent,) = store.events.values()
        assert parent.event_time == at(9, 0)
        assert parent.detected_at == at(9, 5)

    asyncio.run(exercise())


def test_non_minute_receipt_policy_keeps_pending_bar_eligible(monkeypatch):
    import asyncio
    from dataclasses import replace

    async def exercise():
        monkeypatch.setitem(globals(), "POLICY", replace(POLICY, receipt_seconds=200))
        store, record = await _recording_fixture(monkeypatch)
        store.bars = [bar("005930", at(9, 0), 103, delay=2)]
        await record(at(9, 0), at(9, 1), at(9, 4, 5))
        assert not store.events
        assert store.runs[-1][3]["evaluation_outcomes"]["005930"] == {"pending": 1}
        await record(at(9, 0), at(9, 1), at(9, 4, 20))
        assert len(store.events) == 1

    asyncio.run(exercise())


def test_late_visibility_gap_preserves_frozen_suffix_and_late_comparison(monkeypatch):
    import asyncio

    async def exercise():
        store, record = await _recording_fixture(monkeypatch)
        symbol = "005930"
        store.bars = [bar(symbol, at(9, 0), 100), bar(symbol, at(9, 3), 105)]
        await record(at(9, 0), at(9, 5), at(9, 8))
        (parent,) = store.events.values()
        store.bars += [
            bar(symbol, at(9, 1), 103),
            bar(symbol, at(9, 2), 104, delay=181),
        ]
        await record(at(9, 0), at(9, 5), at(9, 9))
        assert list(store.events.values()) == [parent]
        coverage = store.runs[-1][3]
        assert coverage["late_visibility_gaps"][0]["bar_start"] == str(at(9, 1))
        assert (
            coverage["evaluation_outcomes"][symbol]["late_visibility_provenance_gap"]
            == 1
        )
        assert (
            coverage["suppressed"][0]["reason"]
            == "backfill_or_receipt_unproven_or_late"
        )

    asyncio.run(exercise())


def test_partial_holdings_do_not_remove_omitted_positions():
    import asyncio
    from unittest.mock import AsyncMock, Mock

    from app.services.intraday_events.recorder import _universe

    async def exercise():
        rows = Mock()
        rows.mappings.return_value = [
            {
                "id": 1,
                "account": "kis:test",
                "known_at": at(8, 0),
                "reasons": [],
                "holdings": [{"symbol": "005930", "currency": "KRW", "quantity": 1}],
            },
            {
                "id": 2,
                "account": "kis:test",
                "known_at": at(9, 0),
                "reasons": ["invalid_broker_holding"],
                "holdings": [{"symbol": "000660", "currency": "KRW", "quantity": 1}],
            },
            {
                "id": 3,
                "account": "kis:test",
                "known_at": at(10, 0),
                "reasons": [],
                "holdings": [],
            },
        ]
        watch = Mock()
        watch.mappings.return_value.all.return_value = []
        other = Mock()
        other.mappings.return_value = []
        db = Mock(execute=AsyncMock(side_effect=[rows, watch, other, other]))
        _, membership = await _universe(db, at(0, 0), at(11, 0))
        assert membership["005930"] == [(at(8, 0), at(10, 0))]
        assert membership["000660"] == [(at(9, 0), at(10, 0))]
        assert "market = 'kr'" in str(db.execute.await_args_list[0].args[0])
        assert "invalid_broker_holding" in str(db.execute.await_args_list[0].args[0])

    asyncio.run(exercise())


def test_existing_disclosure_reconciles_outside_range_even_when_unclassified(
    monkeypatch,
):
    import asyncio
    from dataclasses import replace
    from unittest.mock import AsyncMock

    from app.services.intraday_events import recorder

    async def exercise():
        _, record = await _recording_fixture(monkeypatch)
        previous = Event(
            identity("disclosure"),
            "005930",
            None,
            None,
            "disclosure",
            None,
            DAY,
            "date",
            at(9, 0),
            at(10, 0),
            "direct",
            {"category": "order_win"},
        )
        changed = replace(
            previous,
            event_time=at(10, 15),
            precision="minute",
            payload={"category": None},
        )
        monkeypatch.setattr(
            recorder, "read_evidence", AsyncMock(return_value=([changed], False, []))
        )
        writer = AsyncMock(return_value=previous)
        monkeypatch.setattr(recorder, "append_disclosure", writer)
        assert await record(at(9, 0), at(10, 0), at(10, 30)) == []
        writer.assert_awaited_once()
        assert writer.await_args.args[2] == changed
        assert writer.await_args.kwargs == {"allow_new": False, "reconcile_day": DAY}

    asyncio.run(exercise())


def test_pinned_dictionary_retains_overlapping_multiword_competitors():
    from app.services.intraday_events.inputs import news_events
    from app.services.intraday_events.store import news_match_invalidated

    row = {
        "id": 1,
        "symbol": "005930",
        "url": "fixture:news",
        "title": "ABC DEF",
        "summary": None,
        "relation_type": "direct",
        "first_received_at": at(9, 2),
        "published_at": at(9, 1),
        "published_precision": "minute",
        "revised_at": None,
        "relation_evidence": {
            "kind": "title_or_summary_name_match",
            "matched_term": "ABC DEF",
        },
    }
    (event,) = news_events(
        [row],
        "fixture",
        at(9, 30),
        [
            ("005930", "ABC DEF"),
            ("000660", "DEF GHI JKL"),
        ],
    )
    assert not news_match_invalidated(
        event.payload, event.symbol, "ABC DEF reported earnings"
    )
    assert news_match_invalidated(event.payload, event.symbol, "ABC DEF GHI JKL")


def test_news_revision_proves_late_availability_without_relation_clock():
    from dataclasses import replace

    (price,) = price_events([bar("005930", at(9, 0), 103)], {}, at(9, 15), POLICY)[0]
    news = replace(
        price,
        kind="news",
        event_time=at(9, 1),
        first_received_at=at(9, 2),
        payload={"verified_at": None, "content_revised_at": at(9, 30)},
    )
    assert (
        attach_evidence(price, news, at(9, 0), POLICY).payload["availability"]
        == "after_detection"
    )
    unrevised = replace(news, payload={"verified_at": None})
    assert (
        attach_evidence(price, unrevised, at(9, 0), POLICY).payload["availability"]
        == "unknown"
    )


def test_older_invocation_does_not_restore_future_sealed_crossing(monkeypatch):
    import asyncio

    async def exercise():
        store, record = await _recording_fixture(monkeypatch)
        store.bars = [bar("005930", at(9, 0), 100), bar("005930", at(9, 1), 103)]
        # A concurrent invocation has sealed the earlier bar as a pre-range input.
        await record(at(9, 2), at(9, 3), at(9, 5))
        assert not store.events
        assert await record(at(9, 0), at(9, 3), at(9, 3)) == []
        assert not store.events
        assert store.runs[-1][3]["evaluation_outcomes"]["005930"] == {"pending": 2}

    asyncio.run(exercise())


def test_comparison_only_suffix_does_not_hide_newly_visible_crossing(monkeypatch):
    import asyncio

    async def exercise():
        store, record = await _recording_fixture(monkeypatch)
        store.bars = [
            bar("005930", at(9, 0), 100),
            bar("005930", at(9, 2), 105, backfill=True),
        ]
        await record(at(9, 0), at(9, 3), at(9, 7))
        assert not store.events
        store.bars.append(bar("005930", at(9, 1), 103))
        await record(at(9, 0), at(9, 3), at(9, 8))
        (event,) = store.events.values()
        assert event.event_time == at(9, 1)

    asyncio.run(exercise())


def test_older_invocation_with_future_seal_does_not_publish_later_bar(monkeypatch):
    import asyncio

    async def exercise():
        store, record = await _recording_fixture(monkeypatch)
        store.bars = [bar("005930", at(9, 0), 103), bar("005930", at(9, 5), 105)]
        await record(at(9, 0), at(9, 1), at(9, 11))
        assert len(store.events) == 1
        assert await record(at(9, 0), at(9, 6), at(9, 10)) == []
        assert len(store.events) == 1
        assert store.runs[-1][3]["evaluation_outcomes"]["005930"] == {"pending": 2}
        await record(at(9, 0), at(9, 6), at(9, 12))
        assert len(store.events) == 1
        assert [r.operation for r in store.revisions.values()] == ["alert_threshold"]

    asyncio.run(exercise())


def _news_link_fixture(universe):
    from app.services.intraday_events.inputs import news_events

    article = {
        "id": 22,
        "symbol": "005930",
        "url": "fixture:stable-news",
        "title": "ABC DEF",
        "summary": None,
        "relation_type": "direct",
        "first_received_at": at(9, 2),
        "published_at": at(9, 1),
        "published_precision": "minute",
        "revised_at": None,
        "relation_evidence": {
            "kind": "title_or_summary_name_match",
            "matched_term": "ABC DEF",
        },
    }
    (news,) = news_events([article], "fixture", at(9, 30), universe)
    (price,) = price_events([bar("005930", at(9, 0), 103)], {}, at(9, 15), POLICY)[0]
    return attach_evidence(price, news, at(9, 0), POLICY)


def test_unrelated_universe_change_does_not_append_news_revision():
    base = [("005930", "ABC DEF"), ("000660", "XYZ")]
    first = _news_link_fixture(base)
    second = _news_link_fixture([*base, ("000270", "Other")])
    assert (
        first.payload["evidence"]["name_dictionary"]
        != second.payload["evidence"]["name_dictionary"]
    )
    assert (first.event_id, first.operation, first.ref, first.evidence_version) == (
        second.event_id,
        second.operation,
        second.ref,
        second.evidence_version,
    )


def test_universe_row_order_does_not_change_link_version():
    base = [("005930", "ABC DEF"), ("000660", "XYZ")]
    first = _news_link_fixture(base)
    second = _news_link_fixture(reversed(base))
    assert first.evidence_version == second.evidence_version
    assert first.payload == second.payload


def test_kr_holding_known_at_not_before_read_completion():
    import asyncio
    from unittest.mock import AsyncMock, Mock

    from app.services.intraday_events.recorder import _universe

    async def exercise():
        completed = at(9, 1, 10)
        holdings = Mock()
        holdings.mappings.return_value = [
            {
                "id": 1,
                "account": "kis:test",
                "known_at": completed,
                "reasons": [],
                "holdings": [{"symbol": "005930", "currency": "KRW", "quantity": 1}],
            }
        ]
        watch = Mock()
        watch.mappings.return_value.all.return_value = []
        other = Mock()
        other.mappings.return_value = []
        db = Mock(execute=AsyncMock(side_effect=[holdings, watch, other, other]))
        _, membership = await _universe(db, at(0, 0), at(9, 15))
        query = str(db.execute.await_args_list[0].args[0])
        assert "batch.created_at = kr.created_at" in query
        assert "greatest(kr.observed_at, kr.created_at, batch.observed_at)" in query
        starts, stops = membership["005930"][0]
        assert starts == completed and stops is None
        assert at(9, 1, 2) < starts

    asyncio.run(exercise())
