from datetime import datetime
from decimal import Decimal

from scripts.retro_candidates_day import KST, assemble, markdown, select_misses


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
                "ranking_inputs": {"rsi_14": {"unavailable": "input_missing"}},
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
            "bar_end": at(9, 1),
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
    assert "yes" in candidate[5]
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
    revision = dict(premarket, seq=2, created_at=at(11))
    movers = [mover("000001", "up", "5", 5)]
    (row,) = assemble(body, movers, [], [], [], at(15, 30), 1, [premarket, revision])
    assert "published composite +1" in row[2]
    assert "unchanged" in row[2]
    assert row[6].startswith("received_but_no_reaction")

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
