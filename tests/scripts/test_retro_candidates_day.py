import sqlite3
from datetime import datetime
from decimal import Decimal

from scripts.retro_candidates_day import KST, MINUTES, assemble, markdown, select_misses


def at(hour, minute=0, day=30):
    return datetime(2026, 11, day, hour, minute, tzinfo=KST)


def mover(symbol, side, change, minute):
    return {
        "symbol": symbol,
        "order_type": side,
        "change_rate": Decimal(change),
        "rank": 1,
        "snapshot_at": at(10, minute),
        "collected_at": at(10, minute + 1),
        "id": minute,
    }


def test_misses_rank_each_side_exclude_candidates_and_dedupe():
    movers = [
        mover("000001", "up", "30", 0),
        mover("000002", "up", "20", 2),
        mover("000003", "up", "10", 3),
        mover("000002", "up", "9", 1),
        mover("000004", "down", "-22", 4),
    ]
    assert select_misses(movers, {"000001"}, 1) == {
        "000002": ["up"],
        "000004": ["down"],
    }


def test_preview_preserves_missing_basis_and_uses_receipt_and_bar_clocks():
    body = {
        "bundle_closed_at": at(7, 40).isoformat(),
        "previous_session_date": "2026-11-27",
        "rows": [
            {
                "symbol": "000001",
                "market": "kr",
                "row_kind": "candidate",
                "ranking_inputs": {
                    "rsi_14": {"unavailable": "input_missing"},
                    "disclosures": {
                        "items": [
                            {
                                "revision_id": "2:frozen",
                                "source_name": "market_events:dart",
                                "first_observed_at": at(7, 39).isoformat(),
                            }
                        ]
                    },
                },
            }
        ],
    }
    daily = [
        {"symbol": "000001", "time": at(0, day=27), "close": Decimal(100)},
        {"symbol": "000001", "time": at(0), "close": Decimal(110)},
    ]
    minutes = [
        {
            "symbol": "000001",
            "bar_start": at(9),
            "bar_end": at(9, 1),
            "auction": False,
            "open": Decimal(105),
            "low": Decimal(105),
            "high": Decimal(107),
            "close": Decimal(107),
        }
    ]
    events = [
        {
            "symbol": "000001",
            "kind": "news",
            "receipt": at(10),
            "available_at": at(10),
            "published_at": at(9, 30),
            "published_precision": "minute",
            "ref": 1,
        },
        {
            "symbol": "000001",
            "kind": "disclosure",
            "source_name": "market_events:dart",
            "receipt": at(7, 39),
            "available_at": at(7, 39),
            "ref": 2,
        },
    ]
    candidate, missed = list(
        assemble(
            body,
            [mover("000002", "up", "20", 2)],
            daily,
            minutes,
            events,
            at(15, 30),
            1,
        )
    )
    assert "input_missing" in candidate[2]
    assert "+10.00%" in candidate[3]
    assert "post-hoc publication" in candidate[4]
    assert candidate[5].startswith("no for recorded receipts")
    assert candidate[6].startswith("data_not_collected_or_late")
    assert "close pair unavailable" in missed[3]
    assert "capture" in missed[4]
    assert missed[5].startswith("no for recorded receipts")
    assert missed[6] == "not_in_candidates"
    assert len(list(markdown([candidate, missed]))) == 4


def test_public_premarket_grades_and_intraday_revision():
    body = {
        "bundle_closed_at": at(7, 40).isoformat(),
        "previous_session_date": "2026-11-27",
        "rows": [
            {
                "symbol": "000001",
                "market": "kr",
                "row_kind": "candidate",
                "ranking_inputs": {"rsi_14": {"value": "32"}},
            }
        ],
    }
    premarket = {
        "symbol": "000001",
        "seq": 1,
        "created_at": at(8),
        "grade_value": "strong",
        "grade_quality": "neutral",
        "strategy_rule_version": "v1",
        "action": "watch",
        "action_basis": "scored",
        "disposition": "watch",
        "reason_code": "watch_wait_event",
    }
    revision = dict(
        premarket, seq=2, created_at=at(11), kind="session", trigger_ref=None
    )
    movers = [mover("000001", "up", "5", 5)]
    (row,) = assemble(body, movers, [], [], [], at(15, 30), 1, [premarket, revision])
    assert "published composite +1" in row[2]
    assert "unchanged" in row[2]
    assert row[6].startswith("no_evidence_at_time")

    trigger = {
        "symbol": "000001",
        "kind": "disclosure",
        "receipt": at(10),
        "available_at": at(10),
        "ref": 42,
        "source_name": "market_events:dart",
    }
    linked = dict(revision, kind="event", trigger_ref="42")
    (row,) = assemble(body, [], [], [], [trigger], at(15, 30), 1, [premarket, linked])
    assert row[6].startswith("received_but_no_reaction")

    early = dict(trigger, receipt=at(7, 50), available_at=at(7, 50))
    (row,) = assemble(body, [], [], [], [early], at(15, 30), 1, [premarket, linked])
    assert row[6].startswith("no_evidence_at_time")

    changed = dict(revision, grade_quality="weak")
    (row,) = assemble(body, movers, [], [], [], at(15, 30), 1, [premarket, changed])
    assert "first changed revision v2" in row[2]
    assert row[6].startswith("no_evidence_at_time")


def test_news_receipt_alone_does_not_prove_symbol_link_at_cutoff():
    body = {
        "bundle_closed_at": at(7, 40).isoformat(),
        "previous_session_date": "2026-11-27",
        "rows": [{"symbol": "000001", "market": "kr", "row_kind": "candidate"}],
    }
    news = {
        "symbol": "000001",
        "kind": "news",
        "receipt": at(7, 30),
        "available_at": at(9),
        "published_at": at(7, 25),
        "published_precision": "minute",
        "ref": 10,
    }
    (row,) = assemble(body, [], [], [], [news], at(15, 30), 1)
    assert "07:30:00" in row[4]
    assert row[5].startswith("no for recorded receipts")


def test_disclosure_receipt_without_frozen_symbol_link_is_unknown():
    body = {
        "bundle_closed_at": at(7, 40).isoformat(),
        "previous_session_date": "2026-11-27",
        "rows": [{"symbol": "000001", "market": "kr", "row_kind": "candidate"}],
    }
    event = {
        "symbol": "000001",
        "kind": "disclosure",
        "source_name": "market_events:dart",
        "receipt": at(7, 30),
        "available_at": at(7, 30),
        "ref": 42,
    }
    (row,) = assemble(body, [], [], [], [event], at(15, 30), 1)
    assert "07:30:00" in row[4]
    assert row[5].startswith("unknown")


def test_news_ordering_uses_the_reported_move_direction():
    body = {
        "bundle_closed_at": at(7, 40).isoformat(),
        "previous_session_date": "2026-11-27",
        "rows": [],
    }
    daily = [{"symbol": "000001", "time": at(0, day=27), "close": Decimal(100)}]
    minutes = [
        {
            "symbol": "000001",
            "bar_start": at(9),
            "bar_end": at(9, 1),
            "auction": False,
            "open": Decimal(95),
            "close": Decimal(95),
            "high": Decimal(96),
            "low": Decimal(94),
        },
        {
            "symbol": "000001",
            "bar_start": at(10),
            "bar_end": at(10, 1),
            "auction": False,
            "open": Decimal(110),
            "close": Decimal(111),
            "high": Decimal(112),
            "low": Decimal(109),
        },
    ]
    article = {
        "symbol": "000001",
        "kind": "news",
        "receipt": at(9, 35),
        "available_at": at(9, 35),
        "published_at": at(9, 30),
        "published_precision": "minute",
        "ref": 1,
    }
    (row,) = assemble(
        body, [mover("000001", "up", "11", 5)], daily, minutes, [article], at(15, 30), 1
    )
    assert "post-hoc" not in row[4]


def test_minute_query_keeps_krx_auction_and_excludes_other_boundary_bars():
    with sqlite3.connect(":memory:") as db:
        db.executescript("""
            ATTACH DATABASE ':memory:' AS research;
            ATTACH DATABASE ':memory:' AS public;
            CREATE TABLE research.kr_candles_1m (
                symbol, time_utc, venue, session_segment, source, open, high, low, close, volume
            );
            CREATE TABLE public.kr_auction_minute_revisions (
                symbol, time_utc, venue, open, high, low, close, volume, revised_at
            );
            INSERT INTO research.kr_candles_1m VALUES
                ('000001', '15:29', 'KRX', 'KRX_REGULAR', 'KIS', 100, 100, 100, 100, 1),
                ('000001', '15:30', 'KRX', 'UNKNOWN', 'KIS', 100, 100, 100, 100, 0),
                ('000002', '15:30', 'KRX', 'UNKNOWN', 'TOSS', 100, 100, 100, 100, 1),
                ('000001', '15:31', 'KRX', 'UNKNOWN', 'KIS', 100, 100, 100, 100, 1);
            INSERT INTO public.kr_auction_minute_revisions
                VALUES ('000001', '15:30', 'KRX', 110, 110, 110, 110, 1, '15:35');
        """)
        # Adapt the PostgreSQL array bind and interval syntax for the fixture.
        query = MINUTES.replace("= ANY(:symbols)", "IN ('000001', '000002')")
        query = query.replace(
            "b.time_utc + interval '1 minute' AS bar_end", "b.time_utc AS bar_end"
        )
        db.row_factory = sqlite3.Row
        rows = db.execute(query, {"open": "09:00", "close": "15:30"}).fetchall()
    assert [(row["symbol"], row["close"]) for row in rows] == [
        ("000001", 100),
        ("000001", 110),
    ]
    assert rows[-1]["auction"] == 1
    assert rows[-1]["bar_start"] == "15:30"


def test_frozen_disclosure_can_retain_receipt_from_before_symbol_link():
    body = {
        "bundle_closed_at": at(7, 40).isoformat(),
        "previous_session_date": "2026-11-27",
        "rows": [
            {
                "symbol": "000001",
                "market": "kr",
                "row_kind": "candidate",
                "ranking_inputs": {
                    "disclosures": {
                        "items": [
                            {
                                "revision_id": "42:frozen",
                                "source_name": "market_events:dart",
                                "first_observed_at": at(7, 30).isoformat(),
                            }
                        ]
                    }
                },
            }
        ],
    }
    event = {
        "symbol": "000001",
        "kind": "disclosure",
        "source_name": "market_events:dart",
        "receipt": at(7, 30),
        "available_at": None,
        "ref": 42,
    }
    (row,) = assemble(body, [], [], [], [event], at(15, 30), 1)
    assert "07:30:00" in row[4]
    assert row[5].startswith("unknown")


def test_post_hoc_label_names_upswing_even_when_reported_returns_are_down():
    body = {
        "bundle_closed_at": at(7, 40).isoformat(),
        "previous_session_date": "2026-11-27",
        "rows": [],
    }
    daily = [
        {"symbol": "000001", "time": at(0, day=27), "close": Decimal(100)},
        {"symbol": "000001", "time": at(0), "close": Decimal(90)},
    ]
    minutes = [
        {
            "symbol": "000001",
            "bar_start": at(9),
            "auction": False,
            "open": Decimal(100),
            "high": Decimal(110),
            "low": Decimal(100),
            "close": Decimal(110),
        },
        {
            "symbol": "000001",
            "bar_start": at(11),
            "auction": False,
            "open": Decimal(99),
            "high": Decimal(99),
            "low": Decimal(90),
            "close": Decimal(90),
        },
    ]
    news = {
        "symbol": "000001",
        "kind": "news",
        "receipt": at(10),
        "available_at": at(10),
        "published_at": at(9, 30),
        "published_precision": "minute",
        "ref": 1,
    }
    (row,) = assemble(
        body, [mover("000001", "up", "10", 1)], daily, minutes, [news], at(15, 30), 1
    )
    assert "-10.00%" in row[3]
    assert "post-hoc publication relative to upswing observed by 09:01 KST" in row[4]
