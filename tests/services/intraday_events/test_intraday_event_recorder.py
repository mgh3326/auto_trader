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


def test_toml_decimal_threshold_includes_exact_crossing(tmp_path):
    path = tmp_path / "policy.toml"
    policy_text = Path("config/intraday_events_v1.toml").read_text()
    path.write_text(policy_text.replace('watch_pct = "3"', "watch_pct = 3.1"))
    policy = Policy.load(path)
    assert policy.watch_pct == Decimal("3.1")
    events, _ = price_events(
        [bar("005930", at(9, 0), Decimal("103.1"))], {}, at(9, 5), policy
    )
    assert [event.payload["threshold"] for event in events] == ["watch"]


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
    attached = attach_evidence(
        event, disclosure, at(15, 30) - timedelta(days=1), POLICY
    )
    assert attached is not None
    assert attached.payload["availability"] == "unknown"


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
        "disclosure",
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
