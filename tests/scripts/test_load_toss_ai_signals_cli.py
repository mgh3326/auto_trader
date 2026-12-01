"""Loader CLI: arg validation and file aggregation without a database (hk 7857)."""

from __future__ import annotations

import datetime as dt
import gzip
import json
from pathlib import Path
from typing import Any

import pytest

from scripts.load_toss_ai_signals import load_dates, parse_args

pytestmark = pytest.mark.unit


def _write_lines(path: Path, lines: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.suffix == ".gz":
        with gzip.open(path, "wt", encoding="utf-8") as handle:
            for line in lines:
                handle.write(json.dumps(line, ensure_ascii=False) + "\n")
    else:
        with path.open("w", encoding="utf-8") as handle:
            for line in lines:
                handle.write(json.dumps(line, ensure_ascii=False) + "\n")


def _detail(trace_id: str, code: str = "A005930") -> dict[str, Any]:
    return {
        "kind": "detail",
        "url": "https://x/detail?productCode=" + code,
        "status": 200,
        "trace_id": trace_id,
        "received_at": "2026-11-30T23:20:00Z",
        "body": {
            "signalId": "sig-" + trace_id,
            "traceId": trace_id,
            "createdAt": "2026-12-01T08:15:00+09:00",
            "signalDirection": "SELL",
            "reasoning": {
                "description": "차익 매물",
                "issue": {"assetName": "삼성전자", "assetCode": code},
                "keywords": ["차익"],
                "news": {"data": []},
            },
            "relatedReasoning": {},
        },
    }


def test_arg_validation() -> None:
    args = parse_args(["--from-date", "2026-11-30", "--to-date", "2026-12-01"])
    assert args.dry_run is True and args.commit is False
    args = parse_args(
        ["--from-date", "2026-11-30", "--to-date", "2026-11-30", "--commit"]
    )
    assert args.dry_run is False


def test_load_dates_aggregates_earliest_receipt(tmp_path: Path) -> None:
    day = tmp_path / "2026-11-30"
    first = _detail("trace-1")
    second = _detail("trace-1")
    second["received_at"] = "2026-11-30T23:35:00Z"
    _write_lines(day / "signals.jsonl", [first, second])
    loaded = load_dates(tmp_path, dt.date(2026, 11, 30), dt.date(2026, 11, 30))
    assert loaded["summary"]["failed"] is False
    assert loaded["summary"]["signals"] == 1
    signal = loaded["signals"][0]
    assert signal["trace_id"] == "trace-1"
    assert signal["symbol"] == "005930"
    assert signal["signal_direction"] == "SELL"
    assert signal["first_received_at"] == dt.datetime(
        2026, 11, 30, 23, 20, tzinfo=dt.UTC
    )


def test_load_dates_reads_gzip_and_skips_errors(tmp_path: Path) -> None:
    day = tmp_path / "2026-11-30"
    error_line = {
        "kind": "detail",
        "url": "https://x/detail",
        "status": 500,
        "error": "boom",
        "received_at": "2026-11-30T23:20:00Z",
    }
    _write_lines(day / "signals.jsonl.gz", [_detail("trace-gz"), error_line])
    loaded = load_dates(tmp_path, dt.date(2026, 11, 30), dt.date(2026, 11, 30))
    assert loaded["summary"]["signals"] == 1
    assert loaded["summary"]["dates"]["2026-11-30"]["skipped"] == 1


def test_missing_date_dir_is_a_failure(tmp_path: Path) -> None:
    loaded = load_dates(tmp_path, dt.date(2026, 11, 30), dt.date(2026, 11, 30))
    assert loaded["summary"]["failed"] is True
    assert loaded["summary"]["dates"]["2026-11-30"]["error"] == "no_capture_file"


def test_feed_line_enriches_detail_row(tmp_path: Path) -> None:
    day = tmp_path / "2026-11-30"
    feed = {
        "kind": "feed",
        "url": "https://x/feed",
        "status": 200,
        "received_at": "2026-11-30T23:25:00Z",
        "body": {
            "traceId": "trace-merge",
            "category": {"type": "급등주"},
            "reasoningSummary": {
                "assetInfo": {"code": "A005930"},
                "investmentType": "단기",
            },
        },
    }
    _write_lines(day / "signals.jsonl", [_detail("trace-merge"), feed])
    loaded = load_dates(tmp_path, dt.date(2026, 11, 30), dt.date(2026, 11, 30))
    assert loaded["summary"]["signals"] == 1
    signal = loaded["signals"][0]
    assert signal["category_type"] == "급등주"
    assert signal["investment_type"] == "단기"
    assert signal["signal_direction"] == "SELL"
