from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from research.minute_store.columns import US_COLUMNS
from research.minute_store.loading import LoaderRefused, NullStore
from research.minute_store.us_corpus import CORPUS, load_us_corpus

from .fakes import FakeStore

T = [
    datetime(2024, 3, 11, 7, 59, tzinfo=UTC),  # 03:59 ET -> UNKNOWN
    datetime(2024, 3, 11, 8, 0, tzinfo=UTC),  # 04:00 EDT -> US_PRE
    datetime(2024, 3, 11, 13, 30, tzinfo=UTC),  # 09:30 -> US_REGULAR
    datetime(2024, 3, 11, 20, 0, tzinfo=UTC),  # 16:00 -> US_POST
]


def _rows(symbol: str, times: list[datetime], session: str) -> list[dict]:
    return [
        {
            "symbol": symbol,
            "ts_utc": t,
            "session_date": session,
            "open": 1.0 + i,
            "high": 2.0 + i,
            "low": 0.5,
            "close": 1.5,
            "volume": 100 + i,
            "trade_count": 7,
            "vwap": 1.2,
        }
        for i, t in enumerate(times)
    ]


def _corpus(root: Path, files: dict[str, list[dict]], declared: int | None) -> None:
    for name, rows in files.items():
        path = root / "dataset" / "freq=1m" / "market=us" / "year=2024" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(pa.Table.from_pylist(rows), path)
    phases = (
        [] if declared is None else [{"timeframe": "1m", "rows_exploration": declared}]
    )
    (root / "manifest.json").write_text(
        json.dumps(
            {
                "corpus_id": CORPUS,
                "generated_at": "2026-08-04T01:02:03Z",
                "phases": phases,
            }
        )
    )


def run(coro):
    return asyncio.run(coro)


def test_load_maps_columns_segments_and_marks_the_batch(tmp_path: Path) -> None:
    _corpus(tmp_path, {"part-2024-00000.parquet": _rows("AAPL", T, "2024-03-11")}, 4)
    store = FakeStore()
    report = run(load_us_corpus(store, tmp_path))
    assert report.ok and report.rows_read == report.rows_inserted == 4
    rows = sorted(store.tables["us_minute_bars"].values(), key=lambda r: r["time_utc"])
    assert list(rows[0]) == list(US_COLUMNS)
    assert [r["session_segment"] for r in rows] == [
        "UNKNOWN",
        "US_PRE",
        "US_REGULAR",
        "US_POST",
    ]
    assert {r["source"] for r in rows} == {"ALPACA"}
    assert {r["venue"] for r in rows} == {"SIP"}
    assert all("backfill" in r["batch_id"] for r in rows)
    assert rows[0]["session_date"].isoformat() == "2024-03-11"
    assert rows[0]["fetched_at"] == datetime(2026, 8, 4, 1, 2, 3, tzinfo=UTC)
    assert report.checks["manifest_rows"]["state"] == "compared"


def test_resume_skips_done_files_and_inserts_nothing_twice(tmp_path: Path) -> None:
    _corpus(tmp_path, {"a.parquet": _rows("AAPL", T, "2024-03-11")}, 4)
    store = FakeStore()
    run(load_us_corpus(store, tmp_path))
    again = run(load_us_corpus(store, tmp_path))
    assert again.files_skipped_resume == 1 and again.files_done == 0
    assert len(store.tables["us_minute_bars"]) == 4


def test_unique_key_makes_a_reloaded_file_insert_zero(tmp_path: Path) -> None:
    _corpus(tmp_path, {"a.parquet": _rows("AAPL", T, "2024-03-11")}, 4)
    store = FakeStore()
    run(load_us_corpus(store, tmp_path))
    store.loads.clear()  # lose the load_manifest, keep the rows
    again = run(load_us_corpus(store, tmp_path))
    assert again.rows_read == 4 and again.rows_inserted == 0


def test_manifest_row_count_mismatch_fails_the_report(tmp_path: Path) -> None:
    _corpus(tmp_path, {"a.parquet": _rows("AAPL", T, "2024-03-11")}, 5)
    report = run(load_us_corpus(FakeStore(), tmp_path))
    assert not report.ok
    assert report.checks["manifest_rows"]["declared_rows_exploration"] == 5


def test_manifest_without_rows_for_freq_is_not_ok(tmp_path: Path) -> None:
    _corpus(tmp_path, {"a.parquet": _rows("AAPL", T, "2024-03-11")}, None)
    report = run(load_us_corpus(FakeStore(), tmp_path))
    assert report.checks["manifest_rows"]["state"] == "manifest_has_no_rows_for_freq"
    assert not report.ok


def test_partial_load_is_not_compared(tmp_path: Path) -> None:
    _corpus(
        tmp_path,
        {
            "a.parquet": _rows("AAPL", T, "2024-03-11"),
            "b.parquet": _rows("MSFT", T, "2024-03-11"),
        },
        8,
    )
    report = run(load_us_corpus(FakeStore(), tmp_path, limit_files=1))
    assert report.checks["manifest_rows"]["state"] == "partial_load_not_compared"
    assert report.files_done == 1


def test_a_bad_file_is_recorded_and_the_run_continues(tmp_path: Path) -> None:
    bad = [
        {k: v for k, v in r.items() if k != "vwap"}
        for r in _rows("BAD", T, "2024-03-11")
    ]
    _corpus(
        tmp_path, {"a.parquet": bad, "b.parquet": _rows("MSFT", T, "2024-03-11")}, 8
    )
    store = FakeStore()
    report = run(load_us_corpus(store, tmp_path))
    assert report.files_error == 1 and report.files_done == 1 and not report.ok
    assert [r["status"] for r in store.loads] == ["error", "done"]
    assert "vwap" in store.loads[0]["reason"]


def test_holdout_session_dates_abort_the_load(tmp_path: Path) -> None:
    _corpus(tmp_path, {"a.parquet": _rows("AAPL", T, "2025-03-11")}, 4)
    store = FakeStore()
    with pytest.raises(LoaderRefused, match="holdout"):
        run(load_us_corpus(store, tmp_path))
    assert not store.tables["us_minute_bars"]


def test_a_holdout_directory_is_never_opened(tmp_path: Path) -> None:
    root = tmp_path / "holdout" / "us-intraday-corpus-v1"
    _corpus(root, {"a.parquet": _rows("AAPL", T, "2024-03-11")}, 4)
    with pytest.raises(LoaderRefused, match="holdout"):
        run(load_us_corpus(FakeStore(), root))


def test_dry_run_reads_and_checks_but_writes_nothing(tmp_path: Path) -> None:
    _corpus(tmp_path, {"a.parquet": _rows("AAPL", T, "2024-03-11")}, 4)
    report = run(load_us_corpus(NullStore(), tmp_path))
    assert report.rows_read == 4 and report.rows_inserted == 0 and report.ok
