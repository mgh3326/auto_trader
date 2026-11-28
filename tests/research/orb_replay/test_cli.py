"""CLI end to end on a mock transport: gates, marker, outputs, failures (no network)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from research.orb_replay import report
from research.orb_replay.cli import REPO_ROOT, run
from research.orb_replay.fetch import KEY_ENV, SECRET_ENV, parse_bar
from research.orb_replay.rules import ET

ENV = {KEY_ENV: "key-sentinel", SECRET_ENV: "secret-sentinel"}


def _no_client() -> httpx.Client:
    raise AssertionError("no network client may be built in this case")


def _session_rows(day: date) -> list[dict[str, Any]]:
    """NVDA rows for one session: a one-bar signal at 09:40, entry 09:41, exit 10:00."""
    rows: list[dict[str, Any]] = []
    for minute in range(9 * 60 + 30, 10 * 60 + 1):
        start = datetime(
            day.year, day.month, day.day, minute // 60, minute % 60, tzinfo=ET
        )
        close = 101.0 if minute == 9 * 60 + 40 else 99.0
        if minute == 9 * 60 + 41:
            open_ = 100.0
        elif minute == 10 * 60:
            open_ = 101.0
        else:
            open_ = 99.0
        high = 100.0 if minute < 9 * 60 + 35 else close + 0.5
        rows.append(
            {
                "t": start.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "o": open_,
                "h": high,
                "l": 98.0,
                "c": close,
                "v": 1000,
            }
        )
    return rows


def _handler(*, fail_after: int | None = None):
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if fail_after is not None and calls["n"] > fail_after:
            return httpx.Response(500, text="upstream trouble")
        start = request.url.params["start"]
        day = datetime.fromisoformat(start).astimezone(ET).date()
        # Only NVDA has bars; QQQ is absent, so every QQQ day is incomplete.
        return httpx.Response(
            200, json={"bars": {"NVDA": _session_rows(day)}, "next_page_token": None}
        )

    return handler, calls


def _factory(handler):
    def make() -> httpx.Client:
        return httpx.Client(
            transport=httpx.MockTransport(handler), follow_redirects=False
        )

    return make


def _no_sleep(_: float) -> None:
    return None


def test_validation_refuses_without_open_validation(tmp_path: Path) -> None:
    code = run(
        ["--period", "validation", "--out", str(tmp_path / "v")],
        environ=ENV,
        client_factory=_no_client,
        sleep=_no_sleep,
    )

    assert code == 2
    assert not (tmp_path / "v").exists()
    assert not (tmp_path / "v.validation-marker.json").exists()


def test_output_inside_the_repo_is_refused_before_any_request(tmp_path: Path) -> None:
    code = run(
        ["--period", "tuning", "--out", str(REPO_ROOT / "research" / "orb_out")],
        environ=ENV,
        client_factory=_no_client,
        sleep=_no_sleep,
    )

    assert code == 2
    assert not (REPO_ROOT / "research" / "orb_out").exists()


def test_missing_credentials_refuse_and_name_only_the_variables(
    tmp_path: Path, capsys
) -> None:
    code = run(
        ["--period", "tuning", "--out", str(tmp_path / "t")],
        environ={},
        client_factory=_no_client,
        sleep=_no_sleep,
    )

    err = capsys.readouterr().err
    assert code == 2
    assert KEY_ENV in err
    assert SECRET_ENV in err
    assert not (tmp_path / "t").exists()


def test_tuning_run_writes_result_report_and_manifest(tmp_path: Path, capsys) -> None:
    handler, calls = _handler()
    out = tmp_path / "tuning"

    code = run(
        ["--period", "tuning", "--out", str(out), "--request-pause", "0"],
        environ=ENV,
        client_factory=_factory(handler),
        sleep=_no_sleep,
    )

    assert code == 0
    assert calls["n"] == 85  # one request per XNYS session in 2026-06-01..09-30
    result = json.loads((out / "result.json").read_text(encoding="utf-8"))
    rows = {(row["symbol"], row["n"]): row for row in result["results"]}
    assert set(rows) == {("NVDA", 1), ("NVDA", 2), ("QQQ", 1), ("QQQ", 2)}

    nvda1 = rows[("NVDA", 1)]
    assert nvda1["sessions"] == 85
    assert nvda1["trade_days"] == 85
    assert nvda1["scored_days"] == 85
    assert nvda1["incomplete_days"] == 0
    assert nvda1["trades"][0]["signal_time_et"] == "09:40"
    assert nvda1["trades"][0]["entry_time_et"] == "09:41"
    assert nvda1["trades"][0]["gross_bp"] == "100.0000"
    cost0 = next(c for c in nvda1["costs"] if c["cost_bp"] == 0)
    assert cost0["total_bp"] == "8500.0000"
    cost25 = next(c for c in nvda1["costs"] if c["cost_bp"] == 25)
    assert cost25["total_bp"] == "6375.0000"

    nvda2 = rows[("NVDA", 2)]
    assert nvda2["no_trade_days"] == 85

    qqq1 = rows[("QQQ", 1)]
    assert qqq1["incomplete_days"] == 85
    assert qqq1["scored_days"] == 0

    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["symbols"]["NVDA"]["fetched_bars"] == 31 * 85
    assert manifest["symbols"]["QQQ"]["fetched_bars"] == 0
    assert len(manifest["symbols"]["NVDA"]["days"]) == 85
    assert (
        (out / "report.md")
        .read_text(encoding="utf-8")
        .startswith("# ORB 1-bar vs 2-bar replay")
    )
    assert not (tmp_path / "tuning.validation-marker.json").exists()


def test_rerun_on_the_same_bars_is_byte_identical(tmp_path: Path) -> None:
    handler, _ = _handler()
    first, second = tmp_path / "a", tmp_path / "b"
    args = ["--period", "validation", "--open-validation", "--request-pause", "0"]

    assert (
        run(
            [*args, "--out", str(first)],
            environ=ENV,
            client_factory=_factory(handler),
            sleep=_no_sleep,
        )
        == 0
    )
    assert (
        run(
            [*args, "--out", str(second)],
            environ=ENV,
            client_factory=_factory(handler),
            sleep=_no_sleep,
        )
        == 0
    )

    for name in ("result.json", "manifest.json", "report.md"):
        assert (first / name).read_bytes() == (second / name).read_bytes()


def test_validation_marker_makes_a_second_run_visible(tmp_path: Path, capsys) -> None:
    handler, _ = _handler()
    out = tmp_path / "validation"
    args = [
        "--period",
        "validation",
        "--open-validation",
        "--out",
        str(out),
        "--request-pause",
        "0",
    ]

    assert (
        run(args, environ=ENV, client_factory=_factory(handler), sleep=_no_sleep) == 0
    )
    marker = tmp_path / "validation.validation-marker.json"
    first = json.loads(marker.read_text(encoding="utf-8"))
    assert first["run_count"] == 1
    assert first["status"] == "completed"
    assert "warning" not in capsys.readouterr().err

    assert (
        run(args, environ=ENV, client_factory=_factory(handler), sleep=_no_sleep) == 0
    )
    second = json.loads(marker.read_text(encoding="utf-8"))
    assert second["run_count"] == 2
    assert "validation run 2" in capsys.readouterr().err


def test_a_fetch_failure_exits_1_and_marks_the_validation_run_failed(
    tmp_path: Path,
) -> None:
    handler, _ = _handler(fail_after=3)
    out = tmp_path / "validation"

    code = run(
        [
            "--period",
            "validation",
            "--open-validation",
            "--out",
            str(out),
            "--request-pause",
            "0",
        ],
        environ=ENV,
        client_factory=_factory(handler),
        sleep=_no_sleep,
    )

    assert code == 1
    assert not (out / "result.json").exists()
    marker = json.loads(
        (tmp_path / "validation.validation-marker.json").read_text(encoding="utf-8")
    )
    assert marker["status"] == "failed"
    assert marker["run_count"] == 1


def test_fetch_failure_message_never_echoes_the_secret(tmp_path: Path, capsys) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text=f"bad {ENV[SECRET_ENV]}")

    code = run(
        ["--period", "tuning", "--out", str(tmp_path / "t"), "--request-pause", "0"],
        environ=ENV,
        client_factory=_factory(handler),
        sleep=_no_sleep,
    )

    err = capsys.readouterr().err
    assert code == 1
    assert "HTTP 401" in err
    assert ENV[SECRET_ENV] not in err


def test_outside_repo_check_refuses_the_repo_and_anything_inside_it(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    with pytest.raises(ValueError):
        report.assert_outside_repo(repo, repo)
    with pytest.raises(ValueError):
        report.assert_outside_repo(repo / "research" / "out", repo)
    assert (
        report.assert_outside_repo(tmp_path / "elsewhere", repo)
        == (tmp_path / "elsewhere").resolve()
    )


def test_bar_parser_is_used_by_the_fake_transport_shape() -> None:
    # The fixture rows the CLI tests send must parse as Alpaca bars.
    # The transport parses JSON with parse_float=Decimal; mirror that here.
    row = json.loads(
        json.dumps(_session_rows(date(2026, 6, 1))[10]), parse_float=Decimal
    )
    bar = parse_bar(row)
    assert bar.start.astimezone(ET).strftime("%H:%M") == "09:40"
