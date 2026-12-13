from __future__ import annotations

import asyncio
import json
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from research.minute_store.columns import KR_COLUMNS
from research.minute_store.loading import LoaderRefused, NullStore
from research.minute_store.toss_staging import CORPUS, load_toss_staging
from research.toss_phase2.contract import SOURCE, STAGING_CONTRACT, VALUE_SEMANTICS

from .fakes import FakeStore

KST = timezone(timedelta(hours=9))
BATCH_ID = "toss-phase2-staging-20260804T103028"


def _end(day: str, clock: str) -> datetime:
    y, m, d = (int(p) for p in day.split("-"))
    h, mi = (int(p) for p in clock.split(":"))
    return datetime(y, m, d, h, mi, tzinfo=KST)


def _row(
    symbol: str, end: datetime, *, volume: float = 10.0, segment: str = "KRX_REGULAR"
):
    close = 11_000.0
    return {
        "time_utc": end.astimezone(UTC),
        "session_date_kst": end.date(),
        "symbol": symbol,
        "session_segment": segment,
        "source": SOURCE,
        "open": close,
        "high": close,
        "low": close,
        "close": close,
        "volume": volume,
        "value": close * volume,
        "value_semantics": VALUE_SEMANTICS,
        "is_padding": volume == 0.0,
        "pre_nxt": None,
        "retrieved_at": datetime(2026, 8, 4, tzinfo=UTC),
        "batch_id": BATCH_ID,
    }


def _staging(
    root: Path, symbols: dict[str, list[dict]], *, declared: int | None = None
):
    root.mkdir(parents=True, exist_ok=True)
    (root / "manifest.json").write_text(
        json.dumps(
            {
                "artifact_state": STAGING_CONTRACT,
                "batch_id": BATCH_ID,
                "symbol_count": len(symbols) if declared is None else declared,
                "window": {"start_date": "2025-01-01", "end_date": "2025-12-31"},
            }
        )
    )
    for symbol, rows in symbols.items():
        meta = {
            b"artifact_state": STAGING_CONTRACT.encode(),
            b"source": SOURCE.encode(),
            b"value_semantics": VALUE_SEMANTICS.encode(),
            b"batch_id": BATCH_ID.encode(),
            b"symbol": symbol.encode(),
            b"request_before": b"2025-12-31T15:30:00+09:00",
            b"next_before": b"2025-01-01T09:00:00+09:00",
        }
        table = pa.Table.from_pylist(rows).replace_schema_metadata(meta)
        directory = root / "data" / f"symbol={symbol}"
        directory.mkdir(parents=True)
        pq.write_table(table, directory / "part-0000.parquet")


def run(coro):
    return asyncio.run(coro)


ROWS = [
    _row("005930", _end("2025-03-03", "09:01")),
    _row("005930", _end("2025-03-04", "09:01")),
    _row("005930", _end("2025-03-04", "09:02"), volume=0.0),
    _row("005930", _end("2025-03-04", "08:01"), segment="NXT_PRE"),
]


def test_rows_map_to_a_combined_venue_with_bar_start_and_purity_flag(tmp_path: Path):
    _staging(tmp_path, {"005930": ROWS})
    store = FakeStore()
    report = run(load_toss_staging(store, tmp_path))
    assert report.ok and report.rows_read == report.rows_inserted == 4
    rows = sorted(store.tables["kr_minute_bars"].values(), key=lambda r: r["time_utc"])
    assert list(rows[0]) == list(KR_COLUMNS)
    assert {r["venue"] for r in rows} == {"COMBINED"}
    assert {r["source"] for r in rows} == {"TOSS"}
    # Toss stamps the bar END; the table stores the bar START
    assert rows[0]["time_utc"] == _end("2025-03-03", "09:00").astimezone(UTC)
    assert [(r["session_date"], r["venue_pure"]) for r in rows] == [
        (date(2025, 3, 3), True),
        (date(2025, 3, 4), False),
        (date(2025, 3, 4), False),
        (date(2025, 3, 4), False),
    ]
    assert {r["value_basis"] for r in rows} == {"CLOSE_X_VOLUME_SYNTHETIC"}
    assert {r["value_reason"] for r in rows} == {None}
    assert sorted(r["is_padding"] for r in rows) == [False, False, False, True]
    assert all("backfill" in r["batch_id"] for r in rows)
    assert {r["session_segment"] for r in rows} == {"KRX_REGULAR", "NXT_PRE"}


def test_resume_and_row_count_evidence(tmp_path: Path):
    _staging(
        tmp_path,
        {"005930": ROWS, "000660": [_row("000660", _end("2025-03-04", "09:01"))]},
    )
    store = FakeStore()
    first = run(load_toss_staging(store, tmp_path, limit_symbols=1))
    assert first.files_done == 1
    second = run(load_toss_staging(store, tmp_path))
    assert second.files_skipped_resume == 1 and second.files_done == 1
    done = {r["file_key"]: r for r in store.loads if r["status"] == "done"}
    assert set(done) == {"symbol=005930", "symbol=000660"}
    assert (
        done["symbol=005930"]["rows_expected"]
        == done["symbol=005930"]["rows_read"]
        == 4
    )
    assert done["symbol=005930"]["reason"] == "duplicates_dropped=0"
    assert second.checks["manifest_symbols"]["ok"]


def test_manifest_symbol_count_mismatch_fails_the_report(tmp_path: Path):
    _staging(tmp_path, {"005930": ROWS}, declared=3)
    report = run(load_toss_staging(FakeStore(), tmp_path))
    assert not report.ok and not report.checks["manifest_symbols"]["ok"]


def test_rows_outside_the_manifest_window_are_an_error_not_a_load(tmp_path: Path):
    _staging(tmp_path, {"005930": [_row("005930", _end("2026-01-05", "09:01"))]})
    store = FakeStore()
    report = run(load_toss_staging(store, tmp_path))
    assert report.files_error == 1 and not store.tables["kr_minute_bars"]
    assert "outside manifest window" in report.errors[0]["reason"]


def test_a_contract_violation_is_recorded_and_the_run_continues(tmp_path: Path):
    bad = _row("000660", _end("2025-03-04", "09:01"))
    bad["value"] = 1.0  # not close * volume
    _staging(tmp_path, {"000660": [bad], "005930": ROWS})
    store = FakeStore()
    report = run(load_toss_staging(store, tmp_path))
    assert report.files_error == 1 and report.files_done == 1
    assert [r["status"] for r in store.loads] == ["error", "done"]


def test_unknown_symbol_and_foreign_directory_are_refused(tmp_path: Path):
    _staging(tmp_path, {"005930": ROWS})
    with pytest.raises(LoaderRefused, match="not in staging"):
        run(load_toss_staging(FakeStore(), tmp_path, symbols=["999999"]))
    with pytest.raises(LoaderRefused, match="staging contract"):
        run(load_toss_staging(FakeStore(), tmp_path / "missing"))


def test_dry_run_inserts_nothing(tmp_path: Path):
    _staging(tmp_path, {"005930": ROWS})
    report = run(load_toss_staging(NullStore(), tmp_path))
    assert report.rows_read == 4 and report.rows_inserted == 0 and report.ok
    assert CORPUS == "toss-phase2-staging"
