"""Synthetic-parquet tests for the corpus reader (no real corpus is read here).

The fixture writes a tiny `dataset/freq=1m` tree with the corpus's column names,
so the pyarrow path (timezone conversion, filters, joins) runs for real.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from research.us_earnings_gap.corpus import aggregate_table, read_session_aggregates
from research.us_intraday_corpus import loader

pa = pytest.importorskip("pyarrow")
pq = pytest.importorskip("pyarrow.parquet")

DAY = date(2024, 6, 7)  # EDT: 09:30 ET == 13:30 UTC


def _et_utc(hh: int, mm: int) -> datetime:
    # Fixed EDT offset (UTC-4) for the June fixture day.
    return datetime(2024, 6, 7, hh + 4, mm, tzinfo=UTC)


def _bars(symbol: str, minutes: list[tuple[int, int]], base: float) -> list[dict]:
    rows = []
    for i, (hh, mm) in enumerate(minutes):
        price = base + i * 0.01
        rows.append(
            {
                "symbol": symbol,
                "ts_utc": _et_utc(hh, mm),
                "session_date": DAY,
                "open": price,
                "high": price + 0.05,
                "low": price - 0.05,
                "close": price + 0.02,
                "volume": 1000,
                "trade_count": 10,
                "vwap": price,
            }
        )
    return rows


def _table(rows: list[dict]):
    schema = pa.schema(
        [
            ("symbol", pa.string()),
            ("ts_utc", pa.timestamp("us", tz="UTC")),
            ("session_date", pa.date32()),
            ("open", pa.float64()),
            ("high", pa.float64()),
            ("low", pa.float64()),
            ("close", pa.float64()),
            ("volume", pa.int64()),
            ("trade_count", pa.int64()),
            ("vwap", pa.float64()),
        ]
    )
    return pa.Table.from_pylist(rows, schema=schema)


def test_aggregate_takes_the_0930_open_and_the_last_regular_close():
    minutes = [(9, 29), (9, 30), (9, 31), (15, 58), (15, 59), (16, 0), (16, 1)]
    rows = _bars("AAA", minutes, 100.0)
    aggs = aggregate_table(_table(rows))
    agg = aggs[("AAA", DAY)]
    # 09:30 bar open is the second regular-session candidate in the input list:
    # rows with minute 569 (09:29) and 960+ (16:00, 16:01) are extended/pre and excluded.
    expected_open = rows[1]["open"]
    expected_exit = rows[4]["close"]  # last regular bar is 15:59
    assert agg.open_price == pytest.approx(expected_open)
    assert agg.open_ts == _et_utc(9, 30)
    assert agg.exit_price == pytest.approx(expected_exit)
    assert agg.last_ts == _et_utc(15, 59)


def test_a_symbol_without_a_0930_bar_has_no_open_print():
    rows = _bars("BBB", [(9, 31), (9, 32), (15, 59)], 20.0)
    agg = aggregate_table(_table(rows))[("BBB", DAY)]
    assert agg.open_price is None and agg.open_ts is None
    assert agg.exit_price is not None


def test_extended_hours_only_day_yields_nothing():
    rows = _bars("CCC", [(7, 0), (8, 30), (16, 30)], 5.0)
    assert aggregate_table(_table(rows)) == {}


def _write_dataset(root, rows: list[dict]) -> None:
    part = root / "dataset" / "freq=1m"
    part.mkdir(parents=True)
    pq.write_table(_table(rows), part / "part-0.parquet")


def test_reader_refuses_without_the_survivorship_acknowledgement(tmp_path):
    _write_dataset(tmp_path, _bars("AAA", [(9, 30), (15, 59)], 100.0))
    with pytest.raises(loader.SurvivorshipBiasNotAcknowledged):
        read_session_aggregates(tmp_path, ["AAA"], start=DAY, end=DAY)


def test_reader_refuses_any_window_that_reaches_the_holdout(tmp_path):
    _write_dataset(tmp_path, _bars("AAA", [(9, 30), (15, 59)], 100.0))
    with pytest.raises(loader.HoldoutAccessDenied):
        read_session_aggregates(
            tmp_path,
            ["AAA"],
            start=DAY,
            end=date(2025, 1, 2),
            acknowledge_survivorship_bias=True,
        )


def test_reader_returns_aggregates_and_names_symbols_with_no_rows(tmp_path):
    _write_dataset(tmp_path, _bars("AAA", [(9, 30), (15, 59)], 100.0))
    aggs, stats = read_session_aggregates(
        tmp_path,
        ["aaa", "ZZZ"],
        start=DAY,
        end=DAY,
        acknowledge_survivorship_bias=True,
        chunk_size=1,
    )
    assert ("AAA", DAY) in aggs
    assert stats.symbols_requested == 2
    assert stats.symbols_with_rows == 1
    assert stats.symbols_without_rows == ["ZZZ"]
    assert stats.chunks == 2
    assert stats.rows_read == 2


def test_reader_session_window_is_clipped_to_exploration_start(tmp_path):
    _write_dataset(tmp_path, _bars("AAA", [(9, 30), (15, 59)], 100.0))
    aggs, _ = read_session_aggregates(
        tmp_path,
        ["AAA"],
        start=date(2010, 1, 1),
        end=DAY,
        acknowledge_survivorship_bias=True,
    )
    assert ("AAA", DAY) in aggs


def test_timestamps_are_stored_in_utc_regardless_of_input_zone(tmp_path):
    # The same instant written in another offset must still read as the 09:30 ET bar.
    row = _bars("AAA", [(9, 30)], 100.0)[0]
    row["ts_utc"] = row["ts_utc"].astimezone(UTC) + timedelta(seconds=0)
    agg = aggregate_table(_table([row]))[("AAA", DAY)]
    assert agg.open_ts.tzinfo is not None
    assert agg.open_ts == _et_utc(9, 30)


def test_window_entirely_before_exploration_is_refused_not_inverted():
    from research.us_earnings_gap.corpus import check_window

    with pytest.raises(ValueError):
        check_window(date(2010, 1, 1), date(2012, 12, 31))
    # A window that straddles the start is clipped, not refused.
    assert check_window(date(2010, 1, 1), date(2016, 6, 30)) == (
        date(2016, 1, 1),
        date(2016, 6, 30),
    )


def test_early_close_day_exits_at_1300_not_the_extended_hours_bar():
    """On a 13:00 early close, bars after 13:00 are extended hours and never the exit."""
    from research.us_earnings_gap.corpus import aggregate_table

    minutes = [(9, 30), (12, 59), (13, 1), (15, 59)]
    rows = _bars("EEE", minutes, 100.0)
    rows[1]["close"] = 101.0
    rows[2]["close"] = 105.0
    rows[3]["close"] = 106.0
    early = aggregate_table(_table(rows), {DAY: 13 * 60})[("EEE", DAY)]
    assert early.exit_price == pytest.approx(101.0)
    assert early.last_ts == _et_utc(12, 59)
    assert early.open_price == pytest.approx(rows[0]["open"])
    ordinary = aggregate_table(_table(rows), {})[("EEE", DAY)]
    assert ordinary.exit_price == pytest.approx(106.0)


def test_session_end_minutes_come_from_the_exchange_calendar():
    from research.us_earnings_gap.corpus import session_end_minutes

    ends = session_end_minutes(date(2024, 11, 25), date(2024, 12, 31))
    assert ends[date(2024, 11, 29)] == 13 * 60  # day after Thanksgiving
    assert ends[date(2024, 12, 24)] == 13 * 60  # Christmas Eve
    assert date(2024, 12, 2) not in ends  # ordinary session
