"""CLI contract for the KRX short-balance import (hk 7347). Dry-run only; no database."""

from __future__ import annotations

import gzip
import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

import scripts.import_krx_short_balance as cli
from app.services.krx_short_balance.parser import EXPECTED_HEADER

pytestmark = pytest.mark.unit

HEADER = ",".join(EXPECTED_HEADER)
STAMP = datetime(2030, 1, 3, 0, 0, tzinfo=UTC)


class _Stub:
    def __call__(self, _day):
        return STAMP


@pytest.fixture(autouse=True)
def _no_calendar(monkeypatch):
    monkeypatch.setattr(cli, "CachedAvailability", lambda: _Stub())


def _extract(tmp_path: Path, lines: list[str]) -> Path:
    path = tmp_path / "extract.csv.gz"
    with gzip.open(path, "wt", encoding="utf-8", newline="") as handle:
        handle.write("\n".join([HEADER, *lines]) + "\n")
    return path


def _summary(capsys) -> dict:
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def test_dry_run_is_the_default_and_reports_counts_without_a_database(
    tmp_path, capsys, monkeypatch
) -> None:
    import app.core.db as db

    def _forbidden(*_a, **_k):
        raise AssertionError("dry-run must not open a database session")

    monkeypatch.setattr(db, "AsyncSessionLocal", _forbidden)
    path = _extract(
        tmp_path,
        ["20240102,1,095570,SYNTH,28619,45252759,147387850,233051708850,0.06"],
    )

    code = cli.main([str(path)])
    summary = _summary(capsys)

    assert code == 0
    assert summary["mode"] == "dry-run"
    assert summary["report"]["valid"] == 1
    assert summary["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
    assert "inserted" not in summary


def test_any_rejected_row_exits_one(tmp_path, capsys) -> None:
    path = _extract(
        tmp_path,
        [
            "20240102,1,095570,SYNTH,28619,45252759,147387850,233051708850,0.06",
            "20240102,9,095570,SYNTH,1,1,1,1,0.1",
        ],
    )

    assert cli.main([str(path)]) == 1
    assert _summary(capsys)["report"]["rejected"] == {"bad_market": 1}


def test_wrong_header_exits_two(tmp_path, capsys) -> None:
    path = tmp_path / "bad.csv.gz"
    with gzip.open(path, "wt", encoding="utf-8") as handle:
        handle.write("date,mkt\n20240102,1\n")

    assert cli.main([str(path)]) == 2
    assert "header" in _summary(capsys)["error"]


def test_missing_path_exits_two(tmp_path, capsys) -> None:
    assert cli.main([str(tmp_path / "absent.csv.gz")]) == 2
    assert "not a file" in _summary(capsys)["error"]


def test_chunk_rows_must_be_positive(tmp_path, capsys) -> None:
    path = _extract(tmp_path, ["20240102,1,095570,X,1,1,1,1,0.1"])

    assert cli.main([str(path), "--chunk-rows", "0"]) == 2
