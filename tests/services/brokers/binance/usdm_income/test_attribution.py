"""Pure attribution and per-position summaries for the income lane (hk 7369)."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal

import pytest

from app.services.brokers.binance.futures_demo.dto import FuturesDemoIncomeEntry
from app.services.brokers.binance.usdm_income import (
    HoldingWindow,
    attribute_entries,
    attribute_entry,
    attribute_records,
    income_summary_to_json,
    summarize_positions,
)
from app.services.brokers.binance.usdm_income.types import (
    IncomeFact,
    IncomeRecord,
    income_time_ms_to_dt,
)

pytestmark = pytest.mark.unit

T0 = dt.datetime(2026, 11, 20, 0, 0, tzinfo=dt.UTC)
T0_MS = int(T0.timestamp() * 1000)


def _ms(offset_s: int) -> int:
    return T0_MS + offset_s * 1000


def _entry(
    tran_id: str,
    *,
    income_type: str = "FUNDING_FEE",
    symbol: str | None = "XRPUSDT",
    income: str = "-0.5",
    time_ms: int = _ms(60),
) -> FuturesDemoIncomeEntry:
    return FuturesDemoIncomeEntry(
        tran_id=tran_id,
        income_type=income_type,
        symbol=symbol,
        income=Decimal(income),
        asset="USDT",
        time_ms=time_ms,
    )


def _window(
    signal_key: str = "sig-1",
    *,
    symbol: str = "XRPUSDT",
    side: str = "BUY",
    entered_at: dt.datetime = T0,
    exit_at: dt.datetime | None = T0 + dt.timedelta(hours=8),
) -> HoldingWindow:
    return HoldingWindow(
        signal_key=signal_key,
        symbol=symbol,
        side=side,
        entered_at=entered_at,
        exit_at=exit_at,
    )


def test_matched_when_time_inside_half_open_window() -> None:
    entry = _entry("t1", time_ms=_ms(60))
    assert attribute_entry(entry, [_window()]) == ("sig-1", "matched")


def test_entered_at_is_inclusive_and_exit_at_is_exclusive() -> None:
    at_entry = _entry("t1", time_ms=_ms(0))
    at_exit = _entry("t2", time_ms=_ms(8 * 3600))
    assert attribute_entry(at_entry, [_window()]) == ("sig-1", "matched")
    assert attribute_entry(at_exit, [_window()]) == (None, "no_window")


def test_open_ended_window_matches_after_exit_would_have_been() -> None:
    window = _window(exit_at=None)
    entry = _entry("t1", time_ms=_ms(99 * 3600))
    assert attribute_entry(entry, [window]) == ("sig-1", "matched")


def test_before_entered_at_is_no_window() -> None:
    entry = _entry("t1", time_ms=_ms(-1))
    assert attribute_entry(entry, [_window()]) == (None, "no_window")


def test_wrong_symbol_is_no_window() -> None:
    entry = _entry("t1", symbol="DOGEUSDT")
    assert attribute_entry(entry, [_window()]) == (None, "no_window")


def test_missing_symbol_is_no_symbol_even_with_windows() -> None:
    entry = _entry("t1", symbol=None)
    assert attribute_entry(entry, [_window()]) == (None, "no_symbol")


def test_overlapping_windows_pick_latest_entered_at() -> None:
    early = _window("sig-early", entered_at=T0)
    late = _window("sig-late", entered_at=T0 + dt.timedelta(hours=1))
    entry = _entry("t1", time_ms=_ms(2 * 3600))
    assert attribute_entry(entry, [early, late]) == ("sig-late", "matched")


def test_attribute_entries_preserves_provider_order() -> None:
    entries = [_entry("b"), _entry("a")]
    attributed = attribute_entries(entries, [_window()])
    assert [item.entry.tran_id for item in attributed] == ["b", "a"]


def _fact(
    signal_key: str | None,
    income_type: str,
    income: str,
    *,
    attribution: str = "matched",
    symbol: str | None = "XRPUSDT",
    asset: str = "USDT",
    time_ms: int = _ms(60),
) -> IncomeFact:
    return IncomeFact(
        signal_key=signal_key,
        attribution=attribution,
        income_type=income_type,
        income=Decimal(income),
        income_time=income_time_ms_to_dt(time_ms),
        symbol=symbol,
        asset=asset,
    )


def _record(
    tran_id: str,
    *,
    signal_key: str | None = None,
    attribution: str = "no_window",
    symbol: str | None = "XRPUSDT",
    asset: str = "USDT",
    income_type: str = "FUNDING_FEE",
    income: str = "-0.5",
    time_ms: int = _ms(60),
) -> IncomeRecord:
    return IncomeRecord(
        id=1,
        tran_id=tran_id,
        income_type=income_type,
        symbol=symbol,
        income=Decimal(income),
        asset=asset,
        income_time=income_time_ms_to_dt(time_ms),
        trade_id=None,
        info=None,
        signal_key=signal_key,
        attribution=attribution,
        first_received_at=T0,
        created_at=T0,
    )


def test_summarize_positions_groups_signed_sums_per_signal() -> None:
    facts = [
        _fact("sig-1", "FUNDING_FEE", "-0.5"),
        _fact("sig-1", "COMMISSION", "-0.001", time_ms=_ms(120)),
        _fact("sig-1", "REALIZED_PNL", "12.34", time_ms=_ms(180)),
        _fact("sig-2", "FUNDING_FEE", "0.25"),
    ]
    windows = [
        _window("sig-1"),
        _window("sig-2", symbol="DOGEUSDT", side="SELL", exit_at=None),
    ]
    summary = summarize_positions(facts, windows)
    assert summary.total_rows == 4
    first, second = summary.positions
    assert first.signal_key == "sig-1"
    assert first.asset == "USDT"
    assert first.funding_fee == Decimal("-0.5")
    assert first.commission == Decimal("-0.001")
    assert first.realized_pnl == Decimal("12.34")
    assert first.row_count == 3
    # Per-type row counts: COMMISSION and REALIZED_PNL have rows, and a type
    # with no rows is simply absent — never reported as an observed zero.
    assert first.rows_by_type == {
        "FUNDING_FEE": 1,
        "COMMISSION": 1,
        "REALIZED_PNL": 1,
    }
    assert first.first_income_time == income_time_ms_to_dt(_ms(60))
    assert first.last_income_time == income_time_ms_to_dt(_ms(180))
    assert second.signal_key == "sig-2"
    assert second.funding_fee == Decimal("0.25")
    assert summary.unattributed == ()


def test_summarize_positions_never_mixes_assets() -> None:
    # Same position, two provider denominations: totals stay per-asset.
    facts = [
        _fact("sig-1", "COMMISSION", "-0.5", asset="USDT"),
        _fact("sig-1", "COMMISSION", "-0.001", asset="BNB", time_ms=_ms(120)),
    ]
    summary = summarize_positions(facts, [_window()])
    assert len(summary.positions) == 2
    by_asset = {p.asset: p for p in summary.positions}
    assert by_asset["USDT"].commission == Decimal("-0.5")
    assert by_asset["BNB"].commission == Decimal("-0.001")
    assert by_asset["USDT"].row_count == 1 and by_asset["BNB"].row_count == 1


def test_unattributed_buckets_split_by_asset() -> None:
    facts = [
        _fact(None, "COMMISSION", "-0.5", attribution="no_window", asset="USDT"),
        _fact(None, "COMMISSION", "-0.001", attribution="no_window", asset="BNB"),
    ]
    summary = summarize_positions(facts, [])
    assert {(row.asset, row.commission) for row in summary.unattributed} == {
        ("USDT", Decimal("-0.5")),
        ("BNB", Decimal("-0.001")),
    }


def test_attribute_records_reattributes_against_current_windows() -> None:
    # Stored while the window was unproven (append-only first observation);
    # the gate re-derives the claim against windows proven now.
    record = _record("t1", signal_key=None, attribution="no_window")
    facts = attribute_records([record], [_window()])
    assert facts[0].signal_key == "sig-1"
    assert facts[0].attribution == "matched"
    summary = summarize_positions(facts, [_window()])
    assert summary.positions[0].signal_key == "sig-1"
    assert summary.unattributed == ()


def test_attribute_records_corrects_a_stale_match() -> None:
    # Stored as matched, but the window no longer covers the row's time
    # (e.g. exit proven later): read-time attribution must not keep it.
    record = _record(
        "t1",
        signal_key="sig-1",
        attribution="matched",
        time_ms=_ms(9 * 3600),  # past the window's exit_at
    )
    facts = attribute_records([record], [_window()])
    assert facts[0].signal_key is None
    assert facts[0].attribution == "no_window"
    summary = summarize_positions(facts, [_window()])
    assert summary.positions == ()
    assert summary.unattributed[0].reason == "no_window"


def test_summarize_positions_buckets_unattributed_by_reason_and_symbol() -> None:
    facts = [
        _fact(None, "FUNDING_FEE", "-0.1", attribution="no_window"),
        _fact(None, "COMMISSION", "-0.01", attribution="no_window"),
        _fact(None, "FUNDING_FEE", "-9", attribution="no_symbol", symbol=None),
    ]
    summary = summarize_positions(facts, [])
    assert summary.positions == ()
    buckets = {(row.reason, row.symbol): row for row in summary.unattributed}
    window_bucket = buckets[("no_window", "XRPUSDT")]
    assert window_bucket.rows == 2
    assert window_bucket.funding_fee == Decimal("-0.1")
    assert window_bucket.commission == Decimal("-0.01")
    # Only FUNDING_FEE and COMMISSION rows exist — no zero-filled third type.
    assert window_bucket.rows_by_type == {"FUNDING_FEE": 1, "COMMISSION": 1}
    symbol_bucket = buckets[("no_symbol", None)]
    assert symbol_bucket.rows == 1
    assert symbol_bucket.funding_fee == Decimal("-9")


def test_income_summary_to_json_is_json_safe_with_string_decimals() -> None:
    import json

    facts = [
        _fact("sig-1", "FUNDING_FEE", "-0.123456789012345678"),
        _fact(None, "COMMISSION", "-0.001", attribution="no_window"),
    ]
    payload = income_summary_to_json(summarize_positions(facts, [_window()]))
    text = json.dumps(payload)  # must not raise
    assert '"funding_fee": "-0.123456789012345678"' in text
    assert payload["positions"][0]["symbol"] == "XRPUSDT"
    assert payload["positions"][0]["asset"] == "USDT"
    assert payload["positions"][0]["rows_by_type"] == {"FUNDING_FEE": 1}
    assert payload["positions"][0]["exit_at"] is not None
    assert payload["unattributed"][0]["reason"] == "no_window"
    assert payload["unattributed"][0]["asset"] == "USDT"
