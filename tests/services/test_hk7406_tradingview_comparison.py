from __future__ import annotations

import json
from argparse import ArgumentTypeError
from datetime import datetime
from pathlib import Path

import pytest

from app.services.brokers.binance.trend.tradingview_comparison import compare_signals
from scripts.compare_tradingview_signals import _close_times_between, _timestamp

FIXTURE = (
    Path(__file__).parents[1]
    / "fixtures"
    / "tradingview_alerts"
    / "hk7406_comparison.json"
)


def test_comparison_matches_contract_and_reports_gaps_duplicates_latency_and_virtuals() -> (
    None
):
    fixture = json.loads(FIXTURE.read_text())
    for row in fixture["alerts"]:
        for field in ("bar_close", "alert_fired_at", "received_at"):
            row[field] = datetime.fromisoformat(row[field].replace("Z", "+00:00"))

    duplicate_deliveries = [
        {
            "signal_id": "tv-00-buy",
            "received_at": datetime.fromisoformat("2026-11-01T00:00:05+00:00"),
        }
    ]
    report = compare_signals(
        fixture["alerts"], fixture["at_signals"], duplicate_deliveries
    )

    assert report["counts"] == {
        "tradingview_alerts": 4,
        "at_signals": 3,
        "matched": 1,
        "missing_tradingview_alerts": 2,
        "extra_tradingview_alerts": 2,
        "direction_mismatches": 1,
        "duplicate_alerts": 1,
        "duplicate_signal_keys": 1,
        "alerts_excluded_due_to_incomplete_market_data": 0,
    }
    assert report["latency"][0] == {
        "signal_id": "tv-00-buy",
        "bar_close_to_alert_ms": 3000.0,
        "alert_to_receive_ms": 1000.0,
    }
    assert report["virtual_fills"]["broker_fills_included"] is False
    assert report["virtual_fills"]["tradingview"] == []
    assert report["matched"][0]["price_delta"] == "0.25"


def test_incomplete_market_data_is_inconclusive_not_an_extra_alert() -> None:
    fixture = json.loads(FIXTURE.read_text())
    for row in fixture["alerts"]:
        for field in ("bar_close", "alert_fired_at", "received_at"):
            row[field] = datetime.fromisoformat(row[field].replace("Z", "+00:00"))
    unavailable = fixture["alerts"][0]["bar_close"]

    report = compare_signals(
        fixture["alerts"],
        fixture["at_signals"],
        unavailable_closes=[unavailable],
    )

    assert report["counts"]["alerts_excluded_due_to_incomplete_market_data"] == 1
    assert report["counts"]["extra_tradingview_alerts"] == 2
    assert report["excluded_alerts_due_to_incomplete_market_data"] == [
        {"signal_id": "tv-00-buy", "bar_close": unavailable}
    ]
    assert all(
        "tv-00-buy" not in extra["signal_ids"]
        for extra in report["extra_tradingview_alerts"]
    )


def test_comparison_rejects_other_instrument_or_strategy() -> None:
    alert = {
        "signal_id": "x",
        "strategy": "OTHER",
        "strategy_version": "v1",
        "symbol": "BINANCE:BTCUSDT.P",
        "timeframe": "4h",
        "bar_close": datetime.fromisoformat("2026-11-01T00:00:00+00:00"),
        "side": "BUY",
        "alert_fired_at": datetime.fromisoformat("2026-11-01T00:00:01+00:00"),
        "received_at": datetime.fromisoformat("2026-11-01T00:00:02+00:00"),
    }
    try:
        compare_signals([alert], [])
    except ValueError as exc:
        assert "outside the supported" in str(exc)
    else:
        raise AssertionError("unsupported contracts must not be compared")


def test_close_window_keeps_fractional_bounds_and_half_open_semantics() -> None:
    start_at = datetime.fromisoformat("2026-11-01T00:00:00.000500+00:00")
    end_at = datetime.fromisoformat("2026-11-01T04:00:00.000500+00:00")
    four_hour = datetime.fromisoformat("2026-11-01T04:00:00+00:00")

    assert _close_times_between(start_at, end_at) == (
        int(four_hour.timestamp() * 1000),
    )
    assert _close_times_between(start_at, four_hour) == ()
    assert _close_times_between(four_hour, end_at) == (
        int(four_hour.timestamp() * 1000),
    )


def test_cli_timestamp_precision_matches_millisecond_window_bounds() -> None:
    assert _timestamp("2026-11-01T00:00:00.001Z").microsecond == 1000
    with pytest.raises(ArgumentTypeError, match="millisecond precision"):
        _timestamp("2026-11-01T00:00:00.000001Z")
