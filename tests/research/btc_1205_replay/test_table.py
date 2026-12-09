"""Reproduction-table builder on synthetic inputs (hk 8591)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from research.btc_1205_replay import table as T
from research.btc_1205_replay.fetch import Bar


def one(
    open_kst: datetime, o: str, h: str, low: str, c: str, ts: int | None = 1
) -> Bar:
    return Bar(
        open_kst.astimezone(UTC),
        Decimal(o),
        Decimal(h),
        Decimal(low),
        Decimal(c),
        Decimal(1),
        Decimal(1),
        ts,
    )


def stored_candle(bar: Bar, ingested: str, event: str) -> dict:
    return {
        "time": bar.open_utc.isoformat(),
        "open": float(bar.open),
        "high": float(bar.high),
        "low": float(bar.low),
        "close": float(bar.close),
        "source": "upbit_rest_1m",
        "ingested_at": ingested,
        "source_event_at": event,
    }


def test_first_receipt_is_the_later_of_ingest_and_event_page_time() -> None:
    row = {
        "ingested_at": "2026-12-05T10:34:19.054+00:00",
        "source_event_at": "2026-12-05T10:34:19.040+00:00",
    }
    assert T.first_receipt(row) == T.parse_ts("2026-12-05T10:34:19.054+00:00")
    assert T.first_receipt(None) is None
    assert T.first_receipt({"time": "x"}) is None


def test_recorded_book_and_trades_are_always_unknown_for_the_sealed_day() -> None:
    m = T.MOMENTS[0]
    bar = one(m.bar_open, "10", "11", "9", "10", ts=1796000000000)
    stored = {
        "candles_1m": [
            stored_candle(bar, "2026-12-05T10:34:19+00:00", "2026-12-05T10:34:18+00:00")
        ],
        "level_plans": [],
        "scoring_runs": [],
        "exec_candidate_snapshots": [],
        "holdings": [],
        "live_orders": [],
        "proposals": [],
        "notices": [],
    }
    (row,) = T.build_table([bar], [], stored, moments=(m,))
    assert (
        row["recorded_book_levels"].startswith("UNKNOWN")
        and "봉인" in row["recorded_book_levels"]
    )
    assert row["recorded_public_trades"].startswith("UNKNOWN")
    assert row["first_receipt"]["at_first_receipt_kst"].startswith("12-05 19:34:19")
    # nothing stored before that time: unknown, not an empty success
    assert row["at_stored"]["level_plan"].startswith("UNKNOWN")
    assert row["at_stored"]["scoring_run"].startswith("UNKNOWN")


def test_a_bar_missing_from_stored_rows_gives_an_unknown_state_not_a_guess() -> None:
    m = T.MOMENTS[1]
    bar = one(m.bar_open, "10", "11", "9", "10")
    stored = {
        "candles_1m": [],
        "level_plans": [],
        "scoring_runs": [],
        "exec_candidate_snapshots": [],
        "holdings": [],
        "live_orders": [],
        "proposals": [],
        "notices": [],
    }
    (row,) = T.build_table([bar], [], stored, moments=(m,))
    assert row["first_receipt"]["at_first_receipt_kst"].startswith("UNKNOWN")
    assert row["at_stored"].startswith("UNKNOWN")


def test_invalidation_check_reports_both_the_plan_in_force_and_the_last_buy_plan() -> (
    None
):
    plans = [
        {
            "id": 1,
            "plan_version": 40,
            "side": "buy",
            "state": "active",
            "invalidation_price": 59466000.0,
            "created_at": "2026-12-04T19:17:59+00:00",
        },
        {
            "id": 2,
            "plan_version": 47,
            "side": "reduce",
            "state": "active",
            "invalidation_price": 48757000.0,
            "created_at": "2026-12-05T09:17:57+00:00",
        },
    ]
    at = datetime(2026, 12, 5, 10, 34, tzinfo=UTC)
    got = T.invalidation_check(plans, {"low": "58895000"}, at)
    assert [g["plan_version"] for g in got] == [47, 40]
    assert [g["price_at_or_below_invalidation"] for g in got] == [False, True]
    assert all(g["state_stored"] == "active" for g in got)


def test_order_reach_keeps_the_ambiguous_minute_apart_and_never_says_filled() -> None:
    placed = datetime(2026, 12, 5, 11, 1, 19, tzinfo=UTC)
    base = datetime(2026, 12, 5, 11, 0, tzinfo=UTC)
    bars = [
        Bar(
            base + timedelta(minutes=i),
            Decimal(100),
            Decimal(100),
            Decimal(low),
            Decimal(100),
            Decimal(1),
            Decimal(1),
            1,
        )
        for i, low in enumerate(["100", "90", "100", "70"])
    ]
    got = T.order_reach(bars, Decimal("80"), placed)
    assert (
        got["same_minute_bar_low"] == "90" and got["same_minute_bar_reached"] is False
    )
    assert got["first_reach_bar_low"] == "70" and got["reach_kind"] == "through"
    assert got["fill"].startswith("UNKNOWN")
    assert T.order_reach(bars, Decimal("60"), placed)["reach_kind"] is None


def test_fifteen_minute_aggregation_needs_all_fifteen_minutes() -> None:
    start = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
    bars = [
        one(start + timedelta(minutes=i), "10", str(10 + i), "9", str(10 + i), None)
        for i in range(15)
    ]
    (agg,) = T.aggregate_15m(bars)
    assert (
        agg.high == Decimal(24) and agg.close == Decimal(24) and agg.open == Decimal(10)
    )
    assert T.aggregate_15m(bars[:14]) == []
