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


def test_first_receipt_is_the_collector_page_time_not_the_database_write_time() -> None:
    row = {
        "ingested_at": "2026-12-05T10:40:00+00:00",  # a later database write
        "source_event_at": "2026-12-05T10:34:19.040+00:00",
    }
    assert T.first_receipt(row) == T.parse_ts("2026-12-05T10:34:19.040+00:00")
    assert T.first_receipt(None) is None
    assert T.first_receipt({"time": "x"}) is None
    # an ingest-only row has no evidenced page receipt
    assert T.first_receipt({"ingested_at": "2026-12-05T10:34:19+00:00"}) is None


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
    assert row["first_receipt"]["at_first_receipt_kst"].startswith("12-05 19:34:18")
    assert row["first_receipt"]["db_written_latest_kst"].startswith("12-05 19:34:19")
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


def _stored(candles=(), **over) -> dict:
    base = {
        "candles_1m": list(candles),
        "level_plans": [],
        "scoring_runs": [],
        "exec_candidate_snapshots": [],
        "holdings": [],
        "live_orders": [],
        "proposals": [],
        "notices": [],
    }
    base.update(over)
    return base


def _fifteen_minutes(
    start: datetime, *, skip: int | None = None, no_event: int | None = None
):
    bars, rows = [], []
    for i in range(15):
        b = one(start + timedelta(minutes=i), "10", "11", "9", "10")
        bars.append(b)
        if i == skip:
            continue
        ev = (
            None
            if i == no_event
            else (b.open_utc + timedelta(minutes=1, seconds=i + 1)).isoformat()
        )
        c = stored_candle(b, (b.open_utc + timedelta(minutes=2)).isoformat(), ev or "")
        if ev is None:
            c["source_event_at"] = None
        rows.append(c)
    return bars, rows


def test_a_fifteen_minute_bar_is_known_only_when_all_fifteen_components_are_stored() -> (
    None
):
    m = T.MOMENTS[2]
    bars, rows = _fifteen_minutes(m.bar_open)
    (row,) = T.build_table(bars, [], _stored(rows), moments=(m,))
    # latest component receipt (the last minute, i=14), not just the last minute's own
    assert row["first_receipt"]["at_first_receipt_kst"].startswith("12-05 22:45:15")
    assert row["exchange"]["bar_basis"] == "rebuilt_from_15_rest_1m"
    # one component missing / without a page receipt -> UNKNOWN, no at-stored state
    for kw in ({"skip": 3}, {"no_event": 7}):
        bars, rows = _fifteen_minutes(m.bar_open, **kw)
        (row,) = T.build_table(bars, [], _stored(rows), moments=(m,))
        assert row["first_receipt"]["at_first_receipt_kst"].startswith("UNKNOWN")
        assert row["at_stored"].startswith("UNKNOWN")


def test_a_missing_deciding_candle_keeps_the_row_and_marks_invalidation_unknown() -> (
    None
):
    m = T.MOMENTS[2]
    bars, rows = _fifteen_minutes(m.bar_open)
    # 15m candle absent and one REST 1m component absent: nothing complete to use
    (row,) = T.build_table(bars[:-1], [], _stored(rows), moments=(m,))
    assert row["exchange"]["bar_basis"] == "unavailable"
    assert row["exchange"]["bar"]["status"].startswith("UNKNOWN")
    plan = {
        "id": 1,
        "plan_version": 1,
        "created_at": "2026-12-05T00:00:00+00:00",
        "state": "active",
        "reason_code": None,
        "side": "buy",
        "invalidation_price": 5,
        "valid_until": "2026-12-08T00:00:00+00:00",
    }
    (row,) = T.build_table(
        bars[:-1], [], _stored(rows, level_plans=[plan]), moments=(m,)
    )
    assert all(
        i["result"].startswith("UNKNOWN") for i in row["at_stored"]["invalidation"]
    )


def test_a_failed_holdings_observation_never_asserts_a_flat_account() -> None:
    at = T.parse_ts("2026-12-05T12:00:00+00:00")
    failed = {
        "id": 1,
        "observed_at": "2026-12-05T11:00:00+00:00",
        "created_at": "2026-12-05T11:00:01+00:00",
        "holdings": [],
        "reasons": ["holdings_read_failed"],
    }
    assert T.holdings_view([failed], at).startswith("UNKNOWN")
    ok = dict(failed, reasons=[])
    assert "BTC 행 없음" in T.holdings_view([ok], at)["btc_quantity"]
    assert T.holdings_view([], at).startswith("UNKNOWN")


def test_mutable_order_state_is_unknown_when_the_row_changed_after_the_time() -> None:
    at = T.parse_ts("2026-12-05T12:00:00+00:00")
    ledger = {
        "id": 9,
        "created_at": "2026-12-05T11:00:00+00:00",
        "updated_at": "2026-12-05T13:00:00+00:00",
        "reconciled_at": "2026-12-05T13:00:00+00:00",
        "side": "buy",
        "price": 1,
        "quantity": 1,
        "status": "filled",
        "filled_qty": 1,
    }
    prop = {
        "id": 3,
        "created_at": "2026-12-05T11:00:00+00:00",
        "updated_at": "2026-12-05T13:00:00+00:00",
        "lifecycle_state": "filled",
        "rung_state": "filled",
        "thesis": "t",
    }
    out = T.orders_view([ledger], [prop], at)
    assert out[0]["status"].startswith("UNKNOWN") and out[0]["filled_qty"].startswith(
        "UNKNOWN"
    )
    assert out[1]["lifecycle_state"].startswith("UNKNOWN") and out[1][
        "rung_state"
    ].startswith("UNKNOWN")
    early = T.orders_view(
        [
            dict(
                ledger,
                updated_at="2026-12-05T11:00:00+00:00",
                reconciled_at=None,
                status="accepted",
                filled_qty=None,
            )
        ],
        [],
        at,
    )
    assert early[0]["status"] == "accepted" and early[0]["filled_qty"].startswith(
        "UNKNOWN"
    )


def test_a_rung_updated_after_the_time_is_unknown_even_if_the_group_row_is_older() -> (
    None
):
    at = T.parse_ts("2026-12-05T12:00:00+00:00")
    prop = {
        "id": 3,
        "created_at": "2026-12-05T11:00:00+00:00",
        "updated_at": "2026-12-05T11:30:00+00:00",  # group row last written before at
        "lifecycle_state": "submitted",
        "rung_state": "partially_filled",
        "thesis": "t",
        "rung_created_at": "2026-12-05T11:00:00+00:00",
        "rung_updated_at": "2026-12-05T13:00:00+00:00",  # rung moved after at
    }
    (out,) = T.orders_view([], [prop], at)
    assert out["lifecycle_state"] == "submitted"
    assert out["rung_state"].startswith("UNKNOWN")
    early = dict(
        prop, rung_updated_at="2026-12-05T11:10:00+00:00", rung_state="resting"
    )
    assert T.orders_view([], [early], at)[0]["rung_state"] == "resting"
    # an export without the rung's own timestamp cannot establish its state
    legacy = {k: v for k, v in prop.items() if not k.startswith("rung_")}
    assert T.orders_view([], [legacy], at)[0]["rung_state"].startswith("UNKNOWN")
