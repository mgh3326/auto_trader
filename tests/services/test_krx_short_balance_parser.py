"""Parser contract for the KRX short-balance operator extract (hk 7347). Synthetic rows."""

from __future__ import annotations

import gzip
import hashlib
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.services.krx_short_balance.parser import (
    EXPECTED_HEADER,
    ExtractFormatError,
    ExtractReport,
    iter_import_rows,
    sha256_file,
)

pytestmark = pytest.mark.unit

HEADER = ",".join(EXPECTED_HEADER)
STAMP = datetime(2030, 1, 3, 0, 0, tzinfo=UTC)


def _write(tmp_path, lines: list[str]):
    path = tmp_path / "extract.csv.gz"
    with gzip.open(path, "wt", encoding="utf-8", newline="") as handle:
        handle.write("\n".join([HEADER, *lines]) + "\n")
    return path


def _always(_trade_date):
    return STAMP


def _collect(path, available_at=_always):
    report = ExtractReport()
    rows = list(iter_import_rows(path, report, available_at))
    return rows, report


def test_valid_rows_keep_exact_decimals_and_never_the_name(tmp_path) -> None:
    path = _write(
        tmp_path,
        [
            "20240102,1,095570,SYNTH ALPHA,28619,45252759,147387850,233051708850,0.06",
            "20240102,2,006840,SYNTH BETA,0,13247561,0,226400817490,0.00",
        ],
    )

    rows, report = _collect(path)

    assert [(r.market, r.symbol) for r in rows] == [
        ("KOSPI", "095570"),
        ("KOSDAQ", "006840"),
    ]
    first = rows[0]
    assert first.balance_quantity == Decimal("28619")
    assert first.balance_ratio_pct == Decimal("0.06")
    assert first.available_at == STAMP
    assert not hasattr(first, "name")
    assert report.valid == 2
    assert dict(report.rejected) == {}


def test_malformed_rows_are_counted_by_reason_and_not_yielded(tmp_path) -> None:
    path = _write(
        tmp_path,
        [
            "20240102,9,095570,X,1,1,1,1,0.1",  # bad market
            "20240102,1,00684,X,1,1,1,1,0.1",  # bad symbol (5 chars)
            "20240102,1,095570,X,1.5,1,1,1,0.1",  # bad number
            "20240102,1,005930,X,1,1,1,1,-0.1",  # bad ratio
            "20241340,1,005930,X,1,1,1,1,0.1",  # bad date
            "20240102,1,005930,X,1,1,1,1",  # column count
            "20240102,1,095570,X,1,1,1,1,0.1",  # the only valid row
            "20240102,1,095570,DUP,2,2,2,2,0.2",  # duplicate key, first kept
        ],
    )

    rows, report = _collect(path)

    assert [r.symbol for r in rows] == ["095570"]
    assert rows[0].balance_quantity == Decimal("1")
    assert dict(report.rejected) == {
        "bad_market": 1,
        "bad_symbol": 1,
        "bad_number": 1,
        "bad_ratio": 1,
        "bad_date": 1,
        "column_count": 1,
        "duplicate_key": 1,
    }
    assert report.rows_read == 8


def test_unresolved_availability_rejects_the_row(tmp_path) -> None:
    path = _write(
        tmp_path,
        [
            "20240102,1,095570,X,1,1,1,1,0.1",
            "20240103,1,095570,X,1,1,1,1,0.1",
        ],
    )

    rows, report = _collect(
        path, available_at=lambda day: None if day.day == 2 else STAMP
    )

    assert [r.trade_date.day for r in rows] == [3]
    assert report.rejected["available_at_unresolved"] == 1


def test_unsorted_extract_is_a_format_error(tmp_path) -> None:
    path = _write(
        tmp_path,
        [
            "20240103,1,095570,X,1,1,1,1,0.1",
            "20240102,1,095570,X,1,1,1,1,0.1",
        ],
    )

    with pytest.raises(ExtractFormatError, match="sorted"):
        _collect(path)


def test_wrong_header_is_a_format_error(tmp_path) -> None:
    path = tmp_path / "bad.csv.gz"
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        handle.write("date,mkt,code\n20240102,1,095570\n")

    with pytest.raises(ExtractFormatError, match="header"):
        _collect(path)


def test_sha256_matches_the_file_bytes(tmp_path) -> None:
    path = _write(tmp_path, ["20240102,1,095570,X,1,1,1,1,0.1"])

    assert sha256_file(path) == hashlib.sha256(path.read_bytes()).hexdigest()
