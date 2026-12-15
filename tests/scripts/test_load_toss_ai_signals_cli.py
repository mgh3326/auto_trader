"""Loader CLI: arg validation and file aggregation without a database (hk 7857)."""

from __future__ import annotations

import datetime as dt
import gzip
import json
from pathlib import Path
from typing import Any

import pytest

from scripts import load_toss_ai_signals as cli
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


# The _detail fixtures carry a 200 receipt at 2026-11-30T23:20Z.
FRESH_NOW = dt.datetime(2026, 12, 1, 1, 0, tzinfo=dt.UTC)  # 10:00 KST, 1h40m later
STALE_IN_HOURS = dt.datetime(2026, 12, 1, 3, 0, tzinfo=dt.UTC)  # 12:00 KST, 3h40m later
STALE_OUT_OF_HOURS = dt.datetime(2026, 12, 1, 14, 30, tzinfo=dt.UTC)  # 23:30 KST


def _forbidden(received: str = "2026-11-30T23:25:00Z") -> dict[str, Any]:
    return {
        "kind": "feed",
        "url": "https://x/feed",
        "status": 403,
        "body": {"error": {"code": "FORBIDDEN"}},
        "received_at": received,
    }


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


def test_state_file_argument_is_optional() -> None:
    args = parse_args(["--from-date", "2026-11-30", "--to-date", "2026-11-30"])
    assert args.state_file is None


def test_load_dates_aggregates_earliest_receipt(tmp_path: Path) -> None:
    day = tmp_path / "2026-11-30"
    first = _detail("trace-1")
    second = _detail("trace-1")
    second["received_at"] = "2026-11-30T23:35:00Z"
    _write_lines(day / "signals.jsonl", [first, second])
    loaded = load_dates(
        tmp_path,
        dt.date(2026, 11, 30),
        dt.date(2026, 11, 30),
        now=dt.datetime(2026, 12, 2, tzinfo=dt.UTC),
    )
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
    loaded = load_dates(
        tmp_path,
        dt.date(2026, 11, 30),
        dt.date(2026, 11, 30),
        now=dt.datetime(2026, 12, 2, tzinfo=dt.UTC),
    )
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


def _feedline(received: str, body: dict[str, Any], **extra: Any) -> dict[str, Any]:
    line: dict[str, Any] = {
        "kind": "feed",
        "url": "https://x/feed",
        "status": 200,
        "received_at": received,
        "body": body,
    }
    line.update(extra)
    return line


def test_feed_before_detail_keeps_category(tmp_path: Path) -> None:
    day = tmp_path / "2026-11-30"
    feed = _feedline(
        "2026-11-30T23:20:00Z",
        {
            "traceId": "trace-order",
            "category": {"type": "급등주"},
            "reasoningSummary": {"investmentType": "단기"},
        },
    )
    _write_lines(day / "signals.jsonl", [feed, _detail("trace-order")])
    loaded = load_dates(tmp_path, dt.date(2026, 11, 30), dt.date(2026, 11, 30))
    assert loaded["summary"]["signals"] == 1
    signal = loaded["signals"][0]
    assert signal["category_type"] == "급등주"
    assert signal["investment_type"] == "단기"
    assert signal["signal_direction"] == "SELL"


def test_feed_without_trace_joins_by_signal_id(tmp_path: Path) -> None:
    day = tmp_path / "2026-11-30"
    detail = _detail("trace-join")
    detail["body"]["signalId"] = "sig-join"
    feed = _feedline(
        "2026-11-30T23:20:00Z",
        {
            "signalId": "sig-join",
            "category": {"type": "급등주"},
            "reasoningSummary": {"investmentType": "단기"},
        },
    )
    _write_lines(day / "signals.jsonl", [feed, detail])
    loaded = load_dates(tmp_path, dt.date(2026, 11, 30), dt.date(2026, 11, 30))
    assert loaded["summary"]["signals"] == 1
    signal = loaded["signals"][0]
    assert signal["trace_id"] == "trace-join"
    assert signal["category_type"] == "급등주"


def test_feed_only_trace_is_deferred_not_committed(tmp_path: Path) -> None:
    day = tmp_path / "2026-11-30"
    feed = _feedline(
        "2026-11-30T23:20:00Z",
        {
            "traceId": "trace-feed",
            "category": {"type": "급등주"},
            "reasoningSummary": {
                "assetInfo": {"code": "A005930"},
                "investmentType": "단기",
            },
        },
    )
    _write_lines(day / "signals.jsonl", [feed])
    loaded = load_dates(tmp_path, dt.date(2026, 11, 30), dt.date(2026, 11, 30))
    assert loaded["summary"]["signals"] == 0
    assert loaded["news"] == []
    assert loaded["summary"]["feed_only_deferred"] == 1


def test_unjoinable_feed_is_counted(tmp_path: Path) -> None:
    day = tmp_path / "2026-11-30"
    feed = _feedline("2026-11-30T23:20:00Z", {"signalId": "sig-orphan"})
    _write_lines(day / "signals.jsonl", [feed])
    loaded = load_dates(tmp_path, dt.date(2026, 11, 30), dt.date(2026, 11, 30))
    assert loaded["summary"]["signals"] == 0
    assert loaded["summary"]["feed_unjoinable"] == 1


def test_zero_profit_is_kept_not_nulled(tmp_path: Path) -> None:
    from decimal import Decimal

    day = tmp_path / "2026-11-30"
    detail = _detail("trace-zero")
    detail["body"]["reasoning"]["issue"]["profitLossRate"] = 0
    _write_lines(day / "signals.jsonl", [detail])
    loaded = load_dates(
        tmp_path,
        dt.date(2026, 11, 30),
        dt.date(2026, 11, 30),
        now=dt.datetime(2026, 12, 2, tzinfo=dt.UTC),
    )
    assert loaded["summary"]["signals"] == 1
    assert loaded["signals"][0]["profit_loss_rate"] == Decimal(0)


def test_non_200_line_with_a_body_is_skipped(tmp_path: Path) -> None:
    day = tmp_path / "2026-11-30"
    failed = _detail("trace-err")
    failed["status"] = 500
    failed["error"] = {"code": "boom"}
    _write_lines(day / "signals.jsonl", [failed, _detail("trace-ok")])
    loaded = load_dates(tmp_path, dt.date(2026, 11, 30), dt.date(2026, 11, 30))
    assert loaded["summary"]["signals"] == 1
    assert loaded["signals"][0]["trace_id"] == "trace-ok"
    assert loaded["summary"]["dates"]["2026-11-30"]["skipped"] == 1


def test_explicit_null_error_next_to_a_body_is_not_a_failure(tmp_path: Path) -> None:
    day = tmp_path / "2026-11-30"
    line = _detail("trace-null-error")
    line["error"] = None
    _write_lines(day / "signals.jsonl", [line])
    loaded = load_dates(
        tmp_path,
        dt.date(2026, 11, 30),
        dt.date(2026, 11, 30),
        now=dt.datetime(2026, 12, 2, tzinfo=dt.UTC),
    )
    assert loaded["summary"]["signals"] == 1
    assert loaded["summary"]["dates"]["2026-11-30"]["skipped"] == 0


def test_first_received_at_is_the_detail_line_receipt(tmp_path: Path) -> None:
    day = tmp_path / "2026-11-30"
    feed = _feedline(
        "2026-11-30T23:20:00Z",
        {
            "traceId": "trace-pit",
            "category": {"type": "급등주"},
            "reasoningSummary": {"investmentType": "단기"},
        },
    )
    detail = _detail("trace-pit")
    detail["received_at"] = "2026-11-30T23:35:00Z"
    _write_lines(day / "signals.jsonl", [feed, detail])
    loaded = load_dates(tmp_path, dt.date(2026, 11, 30), dt.date(2026, 11, 30))
    signal = loaded["signals"][0]
    # The row's direction and observed_at come from the detail line, so its
    # receipt (not the earlier feed receipt) is what proves the row at a cutoff.
    assert signal["first_received_at"] == dt.datetime(
        2026, 11, 30, 23, 35, tzinfo=dt.UTC
    )
    assert signal["category_type"] == "급등주"


def test_detail_only_trace_waits_for_a_feed_within_the_grace(tmp_path: Path) -> None:
    day = tmp_path / "2026-11-30"
    _write_lines(day / "signals.jsonl", [_detail("trace-wait")])
    inside = load_dates(
        tmp_path,
        dt.date(2026, 11, 30),
        dt.date(2026, 11, 30),
        now=dt.datetime(2026, 11, 30, 23, 40, tzinfo=dt.UTC),
    )
    assert inside["summary"]["signals"] == 0
    assert inside["summary"]["detail_without_feed_deferred"] == 1
    after = load_dates(
        tmp_path,
        dt.date(2026, 11, 30),
        dt.date(2026, 11, 30),
        now=dt.datetime(2026, 12, 1, 1, 0, tzinfo=dt.UTC),
    )
    assert after["summary"]["signals"] == 1
    assert after["summary"]["detail_without_feed_deferred"] == 0


def test_feed_split_across_midnight_joins_via_the_context_day(
    tmp_path: Path,
) -> None:
    feed = _feedline(
        "2026-11-30T23:50:00Z",
        {
            "traceId": "trace-midnight",
            "category": {"type": "급등주"},
            "reasoningSummary": {"investmentType": "단기"},
        },
    )
    _write_lines(tmp_path / "2026-11-30" / "signals.jsonl", [feed])
    detail = _detail("trace-midnight")
    detail["received_at"] = "2026-11-30T15:05:00Z"  # 00:05 KST on 2026-12-01
    _write_lines(tmp_path / "2026-12-01" / "signals.jsonl", [detail])
    loaded = load_dates(tmp_path, dt.date(2026, 12, 1), dt.date(2026, 12, 1))
    assert loaded["summary"]["context"]["date"] == "2026-11-30"
    assert loaded["summary"]["signals"] == 1
    signal = loaded["signals"][0]
    assert signal["trace_id"] == "trace-midnight"
    assert signal["category_type"] == "급등주"
    assert signal["investment_type"] == "단기"


@pytest.mark.asyncio
async def test_incremental_unchanged_run_parses_zero_and_inserts_zero(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    _write_lines(tmp_path / "2026-11-30" / "signals.jsonl", [_detail("trace-state")])
    state_file = tmp_path / "state" / "loader.json"
    calls: list[dict[str, Any]] = []
    original_parse = cli.parse_capture_line

    def counting_parse(line):
        calls.append(line)
        return original_parse(line)

    monkeypatch.setattr(cli, "parse_capture_line", counting_parse)
    commits: list[tuple[list[Any], list[Any]]] = []

    async def fake_commit(signals, news):
        commits.append((signals, news))
        return {
            "toss_ai_signals": len(signals) if len(commits) == 1 else 0,
            "toss_ai_signal_news": len(news) if len(commits) == 1 else 0,
        }

    monkeypatch.setattr(cli, "_commit", fake_commit)
    args = cli.parse_args(
        [
            "--from-date",
            "2026-11-30",
            "--to-date",
            "2026-11-30",
            "--capture-dir",
            str(tmp_path),
            "--state-file",
            str(state_file),
            "--commit",
        ]
    )
    first_code = await cli.run(args, now=dt.datetime(2026, 12, 1, 0, 30, tzinfo=dt.UTC))
    first_summary = json.loads(capsys.readouterr().out)
    assert first_code == cli.EXIT_OK
    assert len(calls) == 1
    second_code = await cli.run(
        args, now=dt.datetime(2026, 12, 1, 0, 30, tzinfo=dt.UTC)
    )
    second_summary = json.loads(capsys.readouterr().out)
    assert second_code == cli.EXIT_OK
    assert len(calls) == 1
    assert commits[1] == ([], [])
    assert second_summary["inserted"] == {
        "toss_ai_signals": 0,
        "toss_ai_signal_news": 0,
    }
    assert second_summary["http_status_counts"] == first_summary["http_status_counts"]
    assert second_summary["http_200_lines"] == first_summary["http_200_lines"]
    assert second_summary["capture_health"] == {
        **first_summary["capture_health"],
        "checked_at": second_summary["capture_health"]["checked_at"],
    }


def test_incremental_append_joins_cached_detail_to_later_feed(
    tmp_path: Path,
) -> None:
    day = tmp_path / "2026-11-30"
    capture = day / "signals.jsonl"
    _write_lines(capture, [_detail("trace-late-feed")])
    state_file = tmp_path / "state.json"
    inside_grace = dt.datetime(2026, 11, 30, 23, 40, tzinfo=dt.UTC)
    first = load_dates(
        tmp_path,
        dt.date(2026, 11, 30),
        dt.date(2026, 11, 30),
        now=inside_grace,
        state_file=state_file,
    )
    assert first["signals"] == []
    cli._save_state(state_file, first["_state"])
    feed = _feedline(
        "2026-11-30T23:45:00Z",
        {
            "traceId": "trace-late-feed",
            "category": {"type": "급등주"},
            "reasoningSummary": {"investmentType": "단기"},
        },
    )
    with capture.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(feed, ensure_ascii=False) + "\n")
    second = load_dates(
        tmp_path,
        dt.date(2026, 11, 30),
        dt.date(2026, 11, 30),
        now=dt.datetime(2026, 11, 30, 23, 50, tzinfo=dt.UTC),
        state_file=state_file,
    )
    assert second["summary"]["dates"]["2026-11-30"]["lines"] == 2
    assert second["summary"]["dates"]["2026-11-30"]["parsed"] == 2
    assert len(second["signals"]) == 1
    assert second["signals"][0]["category_type"] == "급등주"
    assert second["signals"][0]["investment_type"] == "단기"


@pytest.mark.asyncio
async def test_incremental_unchanged_gzip_skips_decode_and_commit(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    _write_lines(
        tmp_path / "2026-11-30" / "signals.jsonl.gz", [_detail("trace-gzip-state")]
    )
    state_file = tmp_path / "state" / "loader.json"
    parse_calls: list[dict[str, Any]] = []
    original_parse = cli.parse_capture_line

    def counting_parse(line):
        parse_calls.append(line)
        return original_parse(line)

    monkeypatch.setattr(cli, "parse_capture_line", counting_parse)
    commit_calls: list[tuple[list[Any], list[Any]]] = []

    async def fake_commit(signals, news):
        commit_calls.append((signals, news))
        return {
            "toss_ai_signals": len(signals) if len(commit_calls) == 1 else 0,
            "toss_ai_signal_news": len(news) if len(commit_calls) == 1 else 0,
        }

    monkeypatch.setattr(cli, "_commit", fake_commit)
    args = cli.parse_args(
        [
            "--from-date",
            "2026-11-30",
            "--to-date",
            "2026-11-30",
            "--capture-dir",
            str(tmp_path),
            "--state-file",
            str(state_file),
            "--commit",
        ]
    )
    now = dt.datetime(2026, 12, 1, 0, 30, tzinfo=dt.UTC)
    assert await cli.run(args, now=now) == cli.EXIT_OK
    capsys.readouterr()
    assert await cli.run(args, now=now) == cli.EXIT_OK
    second = json.loads(capsys.readouterr().out)
    assert len(parse_calls) == 1
    assert commit_calls[1] == ([], [])
    assert second["inserted"] == {"toss_ai_signals": 0, "toss_ai_signal_news": 0}
    record = json.loads(state_file.read_text(encoding="utf-8"))["files"][
        str(tmp_path / "2026-11-30" / "signals.jsonl.gz")
    ]
    assert record["sha256"]


@pytest.mark.parametrize("raw_state", ["[]", "null", '{"version":1}'])
def test_malformed_state_falls_back_to_fresh_capture_read(
    tmp_path: Path, raw_state: str
) -> None:
    _write_lines(tmp_path / "2026-11-30" / "signals.jsonl", [_detail("state-reset")])
    state_file = tmp_path / "loader-state.json"
    state_file.write_text(raw_state, encoding="utf-8")
    loaded = load_dates(
        tmp_path,
        dt.date(2026, 11, 30),
        dt.date(2026, 11, 30),
        now=dt.datetime(2026, 12, 1, 0, 30, tzinfo=dt.UTC),
        state_file=state_file,
    )
    assert loaded["summary"]["failed"] is False
    assert [signal["trace_id"] for signal in loaded["signals"]] == ["state-reset"]


@pytest.mark.parametrize("replacement", ["compressed", "truncated"])
def test_incremental_file_replacement_is_read_from_start(
    tmp_path: Path, replacement: str
) -> None:
    day = tmp_path / "2026-11-30"
    capture = day / "signals.jsonl"
    _write_lines(capture, [_detail("trace-old"), _detail("trace-extra")])
    state_file = tmp_path / "state.json"
    first = load_dates(
        tmp_path,
        dt.date(2026, 11, 30),
        dt.date(2026, 11, 30),
        now=dt.datetime(2026, 12, 2, tzinfo=dt.UTC),
        state_file=state_file,
    )
    first["_state"]["ready"] = {"signals": [], "news": []}
    cli._save_state(state_file, first["_state"])
    if replacement == "compressed":
        capture.unlink()
        _write_lines(day / "signals.jsonl.gz", [_detail("trace-new-gz")])
    else:
        _write_lines(capture, [_detail("trace-new")])
        assert capture.stat().st_size < first["_state"]["files"][str(capture)]["size"]
    second = load_dates(
        tmp_path,
        dt.date(2026, 11, 30),
        dt.date(2026, 11, 30),
        now=dt.datetime(2026, 12, 2, tzinfo=dt.UTC),
        state_file=state_file,
    )
    expected_trace = "trace-new-gz" if replacement == "compressed" else "trace-new"
    assert [signal["trace_id"] for signal in second["signals"]] == [expected_trace]


@pytest.mark.asyncio
async def test_commit_mode_writes_nothing_when_a_date_failed(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    from scripts import load_toss_ai_signals as cli

    calls: list[Any] = []

    async def fake_commit(signals, news):
        calls.append((signals, news))
        return {}

    monkeypatch.setattr(cli, "_commit", fake_commit)
    code = await cli.run(
        cli.parse_args(
            [
                "--from-date",
                "2026-11-30",
                "--to-date",
                "2026-11-30",
                "--capture-dir",
                str(tmp_path),
                "--commit",
            ]
        )
    )
    assert code == cli.EXIT_FAILURE
    assert calls == []
    printed = json.loads(capsys.readouterr().out)
    assert printed["commit_skipped"] == "read_failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("corrupt_day", ["2026-11-29", "2026-11-30"])
async def test_truncated_capture_skips_commit_after_parsing_rows(
    tmp_path: Path, monkeypatch, capsys, corrupt_day: str
) -> None:
    from scripts import load_toss_ai_signals as cli

    _write_lines(tmp_path / "2026-11-30" / "signals.jsonl", [_detail("valid")])
    archive = tmp_path / corrupt_day / "signals.jsonl.gz"
    _write_lines(archive, [_detail("partial")] * 100)
    archive.write_bytes(archive.read_bytes()[:-8])

    async def unexpected_commit(*_args):
        pytest.fail("attempted to commit after an incomplete capture read")

    monkeypatch.setattr(cli, "_commit", unexpected_commit)
    code = await cli.run(
        cli.parse_args(
            [
                "--from-date",
                "2026-11-30",
                "--to-date",
                "2026-11-30",
                "--capture-dir",
                str(tmp_path),
                "--commit",
            ]
        )
    )
    assert code == cli.EXIT_FAILURE
    summary = json.loads(capsys.readouterr().out)
    assert summary["commit_skipped"] == "read_failed"
    scan = (
        summary["dates"][corrupt_day]
        if corrupt_day == "2026-11-30"
        else summary["context"]
    )
    assert scan["parsed"] >= 1
    assert scan["error"] == "EOFError"


@pytest.mark.asyncio
async def test_dry_run_parses_a_capture_without_committing(
    tmp_path, monkeypatch, capsys
):
    from scripts import load_toss_ai_signals as cli

    _write_lines(tmp_path / "2026-11-30" / "signals.jsonl", [_detail("valid")])

    async def unexpected_commit(*_args):
        pytest.fail("dry-run attempted a write")

    monkeypatch.setattr(cli, "_commit", unexpected_commit)
    code = await cli.run(
        cli.parse_args(
            [
                "--from-date",
                "2026-11-30",
                "--to-date",
                "2026-11-30",
                "--capture-dir",
                str(tmp_path),
                "--dry-run",
            ]
        ),
        now=FRESH_NOW,
    )
    assert code == cli.EXIT_OK
    summary = json.loads(capsys.readouterr().out)
    assert summary["signals"] == 1
    assert "inserted" not in summary


def _real_detail(trace_id: str) -> dict[str, Any]:
    """Real shape (hk 8202): no line ``trace_id``, payload under ``body.result``."""
    return {
        "kind": "detail",
        "url": "https://x/detail?productCode=EFNSQQQQM",
        "status": 200,
        "received_at": "2026-12-01T14:57:10Z",
        "body": {
            "result": {
                "signalId": "EQUITY_ETF:EFNSQQQQM:20261201",
                "traceId": trace_id,
                "createdAt": "2026-12-01T14:56:42Z",
                "servingType": "REALTIME",
                "baseDate": "2026-12-01",
                "signalDirection": 1,
                "reasoning": {
                    "description": "AI 반도체주 반등",
                    "issue": {
                        "assetName": "테스트 ETF",
                        "assetType": "ETF",
                        "assetCode": "SQQQ",
                        "profitLossRate": 0.0119,
                        "investmentType": "HOLD",
                    },
                    "news": {"data": []},
                    "keywords": ["반등"],
                },
                "hasRelatedReasoning": False,
            }
        },
    }


def test_real_shaped_lines_load_populated_rows_and_403_feed_is_skipped(
    tmp_path: Path,
) -> None:
    day = tmp_path / "2026-12-01"
    feed_403 = {
        "kind": "feed",
        "url": "https://x/feed",
        "status": 403,
        "body": {"error": {"code": "FORBIDDEN"}},
        "received_at": "2026-12-01T14:57:00Z",
    }
    _write_lines(day / "signals.jsonl", [_real_detail("trace-real"), feed_403])
    loaded = load_dates(
        tmp_path,
        dt.date(2026, 12, 1),
        dt.date(2026, 12, 1),
        now=dt.datetime(2026, 12, 3, tzinfo=dt.UTC),
    )
    assert loaded["summary"]["failed"] is False
    assert loaded["summary"]["signals"] == 1
    assert loaded["summary"]["dates"]["2026-12-01"]["skipped"] == 1
    signal = loaded["signals"][0]
    assert signal["trace_id"] == "trace-real"
    assert signal["signal_id"] == "EQUITY_ETF:EFNSQQQQM:20261201"
    assert signal["base_date"] == dt.date(2026, 12, 1)
    assert signal["signal_direction"] == "1"
    assert signal["observed_at"] == dt.datetime(2026, 12, 1, 14, 56, 42, tzinfo=dt.UTC)
    assert signal["product_code"] == "SQQQ"


def _window_args(tmp_path: Path, *extra: str) -> Any:
    return cli.parse_args(
        [
            "--from-date",
            "2026-11-30",
            "--to-date",
            "2026-11-30",
            "--capture-dir",
            str(tmp_path),
            *extra,
        ]
    )


@pytest.mark.asyncio
async def test_all_403_window_exits_capture_unhealthy(tmp_path, capsys) -> None:
    _write_lines(
        tmp_path / "2026-11-30" / "signals.jsonl",
        [_forbidden(), _forbidden("2026-11-30T23:26:00Z")],
    )
    code = await cli.run(_window_args(tmp_path), now=FRESH_NOW)
    assert code == cli.EXIT_CAPTURE_UNHEALTHY == 3
    summary = json.loads(capsys.readouterr().out)
    assert summary["failed"] is False
    assert summary["http_status_counts"] == {"403": 2}
    assert summary["http_200_lines"] == 0
    assert summary["skipped"] == 2
    assert summary["capture_health"]["reason"] == "no_http_200_lines"
    assert summary["capture_health"]["healthy"] is False


@pytest.mark.asyncio
async def test_all_403_commit_inserts_nothing_and_exits_3(
    tmp_path, monkeypatch, capsys
) -> None:
    _write_lines(tmp_path / "2026-11-30" / "signals.jsonl", [_forbidden()])
    calls: list[Any] = []

    async def fake_commit(signals, news):
        calls.append((signals, news))
        return {"toss_ai_signals": 0, "toss_ai_signal_news": 0}

    monkeypatch.setattr(cli, "_commit", fake_commit)
    code = await cli.run(_window_args(tmp_path, "--commit"), now=FRESH_NOW)
    assert code == cli.EXIT_CAPTURE_UNHEALTHY
    assert calls == [([], [])]
    summary = json.loads(capsys.readouterr().out)
    assert summary["inserted"] == {"toss_ai_signals": 0, "toss_ai_signal_news": 0}
    assert summary["already_present"] == {
        "toss_ai_signals": 0,
        "toss_ai_signal_news": 0,
    }


@pytest.mark.asyncio
async def test_stale_last_200_inside_kst_hours_exits_3(tmp_path, capsys) -> None:
    _write_lines(tmp_path / "2026-11-30" / "signals.jsonl", [_detail("trace-old")])
    code = await cli.run(_window_args(tmp_path), now=STALE_IN_HOURS)
    assert code == cli.EXIT_CAPTURE_UNHEALTHY
    summary = json.loads(capsys.readouterr().out)
    assert summary["capture_health"]["reason"] == "last_ok_stale"
    assert summary["last_ok_received_at"].startswith("2026-11-30 23:20:00")


@pytest.mark.asyncio
async def test_stale_last_200_outside_kst_hours_is_healthy(tmp_path, capsys) -> None:
    _write_lines(tmp_path / "2026-11-30" / "signals.jsonl", [_detail("trace-night")])
    code = await cli.run(_window_args(tmp_path), now=STALE_OUT_OF_HOURS)
    assert code == cli.EXIT_OK
    summary = json.loads(capsys.readouterr().out)
    assert summary["capture_health"]["healthy"] is True
    assert summary["capture_health"]["kst_check_window"] is False


@pytest.mark.asyncio
async def test_mixed_window_inserts_good_rows_then_exits_0(
    tmp_path, monkeypatch, capsys
) -> None:
    _write_lines(
        tmp_path / "2026-11-30" / "signals.jsonl",
        [_detail("trace-ok"), _forbidden()],
    )
    calls: list[Any] = []

    async def fake_commit(signals, news):
        calls.append(signals)
        return {"toss_ai_signals": 1, "toss_ai_signal_news": 0}

    monkeypatch.setattr(cli, "_commit", fake_commit)
    code = await cli.run(_window_args(tmp_path, "--commit"), now=FRESH_NOW)
    assert code == cli.EXIT_OK
    assert [s["trace_id"] for s in calls[0]] == ["trace-ok"]
    summary = json.loads(capsys.readouterr().out)
    assert summary["http_status_counts"] == {"200": 1, "403": 1}
    assert summary["inserted"]["toss_ai_signals"] == 1
    assert summary["already_present"] == {
        "toss_ai_signals": 0,
        "toss_ai_signal_news": 0,
    }
    assert summary["skipped"] == 1


@pytest.mark.asyncio
async def test_rerun_reports_rows_as_already_present(
    tmp_path, monkeypatch, capsys
) -> None:
    _write_lines(tmp_path / "2026-11-30" / "signals.jsonl", [_detail("trace-again")])

    async def fake_commit(signals, news):
        return {"toss_ai_signals": 0, "toss_ai_signal_news": 0}

    monkeypatch.setattr(cli, "_commit", fake_commit)
    code = await cli.run(_window_args(tmp_path, "--commit"), now=FRESH_NOW)
    assert code == cli.EXIT_OK
    summary = json.loads(capsys.readouterr().out)
    assert summary["inserted"]["toss_ai_signals"] == 0
    assert summary["already_present"]["toss_ai_signals"] == 1


@pytest.mark.asyncio
async def test_stale_commit_still_inserts_good_rows_before_exit_3(
    tmp_path, monkeypatch
) -> None:
    _write_lines(
        tmp_path / "2026-11-30" / "signals.jsonl",
        [_detail("trace-stale"), _forbidden()],
    )
    calls: list[Any] = []

    async def fake_commit(signals, news):
        calls.append(signals)
        return {"toss_ai_signals": 1, "toss_ai_signal_news": 0}

    monkeypatch.setattr(cli, "_commit", fake_commit)
    code = await cli.run(_window_args(tmp_path, "--commit"), now=STALE_IN_HOURS)
    assert code == cli.EXIT_CAPTURE_UNHEALTHY
    assert len(calls) == 1 and len(calls[0]) == 1


def test_max_ok_age_argument() -> None:
    assert parse_args(
        ["--from-date", "2026-11-30", "--to-date", "2026-11-30"]
    ).max_ok_age == dt.timedelta(hours=2)
    assert parse_args(
        ["--from-date", "2026-11-30", "--to-date", "2026-11-30", "--max-ok-age", "90m"]
    ).max_ok_age == dt.timedelta(minutes=90)
    with pytest.raises(SystemExit):
        parse_args(
            [
                "--from-date",
                "2026-11-30",
                "--to-date",
                "2026-11-30",
                "--max-ok-age",
                "2x",
            ]
        )
