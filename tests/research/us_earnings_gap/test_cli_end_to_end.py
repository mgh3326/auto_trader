"""End to end on a synthetic corpus: CLI `run` writes a report with separate blocks."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime

import pytest

from research.us_earnings_gap.cli import main

pa = pytest.importorskip("pyarrow")
pq = pytest.importorskip("pyarrow.parquet")

SESSIONS = [
    date(2024, 6, 6),
    date(2024, 6, 7),
    date(2024, 6, 10),
    date(2024, 6, 11),
]  # THU..TUE, EDT
THU, FRI, MON, TUE = SESSIONS


def _et(day: date, hh: int, mm: int) -> datetime:
    # EDT is UTC-4 for every June fixture day.
    return datetime(day.year, day.month, day.day, hh + 4, mm, tzinfo=UTC)


def _rows(symbol: str, day: date, open_price: float, exit_price: float) -> list[dict]:
    base = {
        "symbol": symbol,
        "session_date": day,
        "volume": 1000,
        "trade_count": 1,
        "vwap": None,
    }
    return [
        {
            **base,
            "ts_utc": _et(day, 9, 30),
            "open": open_price,
            "high": open_price,
            "low": open_price,
            "close": open_price,
        },
        {
            **base,
            "ts_utc": _et(day, 10, 0),
            "open": open_price,
            "high": open_price,
            "low": open_price,
            "close": open_price,
        },
        {
            **base,
            "ts_utc": _et(day, 15, 59),
            "open": exit_price,
            "high": exit_price,
            "low": exit_price,
            "close": exit_price,
        },
        {
            **base,
            "ts_utc": _et(day, 16, 30),
            "open": exit_price,
            "high": exit_price,
            "low": exit_price,
            "close": exit_price,
        },  # extended hours: must not count
    ]


def _write_corpus(root) -> None:
    bars = []
    bars += (
        _rows("X", THU, 100, 100)
        + _rows("X", FRI, 105, 110)
        + _rows("X", MON, 110, 110)
        + _rows("X", TUE, 110, 110)
    )
    bars += (
        _rows("Y", THU, 50, 50)
        + _rows("Y", FRI, 50, 50)
        + _rows("Y", MON, 50, 50)
        + _rows("Y", TUE, 50, 50)
    )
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
    part = root / "dataset" / "freq=1m"
    part.mkdir(parents=True)
    pq.write_table(pa.Table.from_pylist(bars, schema=schema), part / "part-0.parquet")


def test_run_writes_alpha_and_provider_blocks_with_input_hashes(tmp_path):
    _write_corpus(tmp_path / "corpus")
    symbols = tmp_path / "universe.txt"
    symbols.write_text("X\nY\n")
    benzinga = tmp_path / "bz.json"
    benzinga.write_text(
        json.dumps(
            {
                "snapshots": [
                    {
                        "fetched_at": "2024-06-01T12:00:00Z",
                        "rows": [
                            {
                                "id": "x",
                                "ticker": "X",
                                "date": "2024-06-06",
                                "time": "16:00:00",
                            }
                        ],
                    }
                ]
            }
        )
    )
    sec = tmp_path / "sec.json"
    sec.write_text(
        json.dumps(
            {
                "filings": [
                    {
                        "ticker": "X",
                        "form": "8-K",
                        "items": "2.02",
                        "accessionNumber": "sx",
                        "acceptanceDateTime": "2024-06-06T20:05:00.000Z",
                    }
                ]
            }
        )
    )
    out = tmp_path / "report.json"

    rc = main(
        [
            "run",
            "--corpus-root",
            str(tmp_path / "corpus"),
            "--symbols-file",
            str(symbols),
            "--benzinga",
            str(benzinga),
            "--sec",
            str(sec),
            "--out",
            str(out),
            "--calendar-min-symbols",
            "1",
            "--acknowledge-survivorship-bias",
        ]
    )
    assert rc == 0
    report = json.loads(out.read_text())
    assert "SURVIVORSHIP_BIASED" in report["label"]
    assert report["run"]["read"]["symbols_with_rows"] == 2
    assert report["run"]["read"]["symbols_without_rows"] == []
    assert set(report["run"]["inputs"]) == {"symbols_file", "benzinga", "sec"}
    assert all(len(v["sha256"]) == 64 for v in report["run"]["inputs"].values())
    # Alpha and providers are separate top-level blocks.
    assert "policies" in report["alpha"] and "providers" in report
    assert "providers" not in report["alpha"]
    primary = report["alpha"]["policies"]["theta_03pct"]
    assert primary["A_price_only"]["trades"] == 1  # X-FRI only; Y is flat
    assert primary["B_price_event_sec"]["trades"] == 1
    assert report["providers"]["coverage"]["sec_events"] == 1
    assert report["providers"]["coverage"]["benzinga_events"] == 1


def test_run_refuses_without_the_flag_and_writes_nothing(tmp_path, capsys):
    _write_corpus(tmp_path / "corpus")
    (tmp_path / "s.txt").write_text("X\n")
    (tmp_path / "b.json").write_text('{"snapshots": []}')
    (tmp_path / "s.json").write_text('{"filings": []}')
    out = tmp_path / "report.json"
    rc = main(
        [
            "run",
            "--corpus-root",
            str(tmp_path / "corpus"),
            "--symbols-file",
            str(tmp_path / "s.txt"),
            "--benzinga",
            str(tmp_path / "b.json"),
            "--sec",
            str(tmp_path / "s.json"),
            "--out",
            str(out),
        ]
    )
    assert rc == 2
    assert not out.exists()


def test_report_records_the_effective_window_and_the_requested_one(tmp_path):
    _write_corpus(tmp_path / "corpus")
    symbols = tmp_path / "universe.txt"
    symbols.write_text("X\n")
    benzinga = tmp_path / "bz.json"
    benzinga.write_text(json.dumps({"snapshots": []}))
    sec = tmp_path / "sec.json"
    sec.write_text(json.dumps({"filings": []}))
    out = tmp_path / "report.json"
    rc = main(
        [
            "run",
            "--corpus-root",
            str(tmp_path / "corpus"),
            "--symbols-file",
            str(symbols),
            "--benzinga",
            str(benzinga),
            "--sec",
            str(sec),
            "--out",
            str(out),
            "--start",
            "2010-01-01",
            "--calendar-min-symbols",
            "1",
            "--acknowledge-survivorship-bias",
        ]
    )
    assert rc == 0
    report = json.loads(out.read_text())
    assert report["window"][0] == "2016-01-01"
    assert report["requested_window"][0] == "2010-01-01"
