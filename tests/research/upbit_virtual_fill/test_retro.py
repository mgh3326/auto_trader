"""First-capture retro assembly and rendering (hk 7591)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from research.upbit_virtual_fill import contracts as c
from research.upbit_virtual_fill import retro

pytestmark = pytest.mark.unit

DAY_START = datetime(2026, 11, 30, tzinfo=c.KST)
DAY_END = datetime(2026, 12, 1, tzinfo=c.KST)
KST_10 = datetime(2026, 11, 30, 10, 0, tzinfo=c.KST)


def captured_row() -> dict:
    return {
        "market": "KRW-EUL",
        "snapshot_id": 7,
        "observed_at": KST_10,
        "executable": False,
        "reasons": ["spread_wide", "depth_thin"],
        "best_bid": Decimal("11.9"),
        "best_ask": Decimal("12.1"),
        "spread_bp": Decimal("168.07"),
        "book_received_at": KST_10,
        "payload": {
            "book": {
                "exchange_time": "2026-11-30T01:00:00+00:00",
                "depth_krw": {"bid_10bp": "1000", "ask_10bp": "2000"},
                "depth_truncated": {"bid_10bp": True},
            }
        },
    }


def build(**overrides):
    kwargs = {
        "day_start": DAY_START,
        "day_end": DAY_END,
        "symbols": ["CASHCAT", "EUL", "GEOD"],
        "bars": {
            "KRW-EUL": {
                "market": "KRW-EUL",
                "last_before_day_at": datetime(2026, 11, 29, 16, 0, tzinfo=UTC),
                "first_in_day_at": datetime(2026, 11, 30, 0, 1, tzinfo=c.KST),
                "first_ingested_in_day_at": datetime(2026, 11, 30, 0, 2, tzinfo=c.KST),
                "first_in_day_close": Decimal("12"),
                "first_in_day_quote_volume": Decimal("5000.5"),
                "bars_in_day": 300,
            }
        },
        "known_instruments": {"KRW-EUL", "KRW-GEOD"},
        "first_candidates": {"KRW-EUL": captured_row()},
        "candidate_counts": {"KRW-EUL": {"snapshots": 40, "snapshots_in_day": 5}},
        "notices": {
            "EUL": [
                {
                    "symbol": "EUL",
                    "release_time_utc": datetime(2026, 11, 30, 0, 30, tzinfo=UTC),
                    "source_event_id": "n2",
                    "first_received_at": datetime(2026, 11, 30, 1, 5, tzinfo=UTC),
                    "notice_kind": "other",
                },
                {
                    "symbol": "EUL",
                    "release_time_utc": datetime(2026, 11, 30, 0, 0, tzinfo=UTC),
                    "source_event_id": "n1",
                    "first_received_at": datetime(2026, 11, 30, 0, 2, tzinfo=UTC),
                    "notice_kind": "warning_designation",
                },
            ]
        },
    }
    kwargs.update(overrides)
    return retro.build_report(**kwargs)


def entry(report: dict, symbol: str) -> dict:
    return next(e for e in report["symbols"] if e["symbol"] == symbol)


def test_symbols_keep_the_requested_order_and_rules_are_stamped() -> None:
    report = build()
    assert [e["symbol"] for e in report["symbols"]] == ["CASHCAT", "EUL", "GEOD"]
    assert report["rules_version"] == c.RULES_VERSION
    assert report["day_kst"] == "2026-11-30"


def test_earliest_stored_is_the_first_bar_when_it_predates_the_capture() -> None:
    eul = entry(build(), "EUL")
    assert eul["earliest_stored"]["source"] == retro.SOURCE_BAR
    assert eul["bars"]["first_in_day_ingested_at"] == "2026-11-30T00:02:00+09:00"
    sources = [t["source"] for t in eul["timeline"]]
    # Notice received 00:02 UTC, candidate capture 01:00 UTC: the notice is first.
    assert sources == [retro.SOURCE_BAR, retro.SOURCE_NOTICE, retro.SOURCE_CANDIDATE]


def test_first_candidate_capture_keeps_book_spread_depth_and_closed_reasons() -> None:
    capture = entry(build(), "EUL")["candidate_capture"]
    assert capture["status"] == "captured"
    assert capture["executable"] is False
    assert capture["reasons"] == ["spread_wide", "depth_thin"]
    assert capture["in_day"] is True
    assert capture["book"]["best_ask"] == "12.1"
    assert capture["book"]["spread_bp"] == "168.07"
    assert capture["book"]["depth_krw"] == {"bid_10bp": "1000", "ask_10bp": "2000"}
    assert capture["book"]["depth_truncated"] == {"bid_10bp": True}


def test_a_symbol_absent_from_every_snapshot_is_reported_not_guessed() -> None:
    geod = entry(build(), "GEOD")
    assert geod["instrument_found"] is True
    assert geod["candidate_capture"] == {
        "status": "not_in_any_snapshot",
        "snapshots": 0,
        "snapshots_in_day": 0,
    }
    assert geod["earliest_stored"] is None
    assert geod["notices"] == {
        "count": 0,
        "without_receipt_time": 0,
        "count_in_day": 0,
        "first": None,
    }


def test_unknown_instrument_is_flagged_and_has_no_bar_section() -> None:
    cashcat = entry(build(), "CASHCAT")
    assert cashcat["instrument_found"] is False
    assert cashcat["bars"] == {"instrument_found": False}


def test_first_notice_is_the_earliest_received_one() -> None:
    notices = entry(build(), "EUL")["notices"]
    assert notices["count"] == 2
    assert notices["first"]["source_event_id"] == "n1"
    assert notices["first"]["notice_kind"] == "warning_designation"


def test_capture_before_the_day_is_flagged_not_in_day() -> None:
    early = captured_row()
    early["observed_at"] = datetime(2026, 11, 29, 9, 0, tzinfo=c.KST)
    early["book_received_at"] = early["observed_at"]
    capture = entry(build(first_candidates={"KRW-EUL": early}), "EUL")[
        "candidate_capture"
    ]
    assert capture["in_day"] is False


def test_markdown_states_caveats_reasons_and_missing_captures() -> None:
    text = retro.render_markdown(build())
    assert "# Upbit first-capture retro 2026-11-30 (KST)" in text
    assert "spread_wide, depth_thin" in text
    assert "not in any snapshot" in text
    assert "Snapshots keep no top-level size" in text
    assert "Binance demo fills are not Upbit fill evidence" in text
    assert "Instrument not found in the stored universe" in text


def test_a_notice_without_receipt_time_is_counted_but_never_ordered() -> None:
    report = build(
        notices={
            "EUL": [
                {
                    "symbol": "EUL",
                    "release_time_utc": None,
                    "source_event_id": "n0",
                    "first_received_at": None,
                    "notice_kind": "other",
                }
            ]
        }
    )
    eul = entry(report, "EUL")
    assert eul["notices"]["count"] == 1
    assert eul["notices"]["without_receipt_time"] == 1
    assert eul["notices"]["first"] is None
    assert retro.SOURCE_NOTICE not in [t["source"] for t in eul["timeline"]]


def test_a_backfilled_bar_is_not_ordered_by_its_market_minute() -> None:
    # The bar's market minute (00:01 KST) predates the notice (09:02 KST), but it
    # was only stored at 11:00 KST: its receipt, not its minute, orders it.
    late = {
        "last_before_day_at": None,
        "first_in_day_at": datetime(2026, 11, 30, 0, 1, tzinfo=c.KST),
        "first_ingested_in_day_at": datetime(2026, 11, 30, 11, 0, tzinfo=c.KST),
        "first_in_day_close": Decimal("12"),
        "first_in_day_quote_volume": Decimal("1"),
        "bars_in_day": 1,
    }
    report = build(bars={"KRW-EUL": late})
    eul = entry(report, "EUL")
    assert [t["source"] for t in eul["timeline"]] == [
        retro.SOURCE_NOTICE,
        retro.SOURCE_CANDIDATE,
        retro.SOURCE_BAR,
    ]
    assert eul["earliest_stored"]["source"] == retro.SOURCE_NOTICE
