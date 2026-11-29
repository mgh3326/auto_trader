"""CLI end to end on a mock transport: gates, marker, outputs, failures (no network)."""

from __future__ import annotations

import hashlib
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


def _registered_registry(root: Path, *, test_look: int = 1) -> Path:
    """Build a registry fixture pinned to the checked-in replay rule source."""
    experiments = root / "research" / "experiments"
    manifests = experiments / "manifests"
    manifests.mkdir(parents=True, exist_ok=True)
    rule_hash = hashlib.sha256(
        (Path(report.__file__).with_name("rules.py")).read_bytes()
    ).hexdigest()
    manifest = {"hashes": {"orb_replay_rule_sha256": rule_hash}}
    manifest_path = manifests / "orb.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    canonical = json.dumps(
        manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    manifest_hash = hashlib.sha256(canonical).hexdigest()
    registry = {
        "hypotheses": [
            {
                "id": "ORB-7197",
                "manifest": "research/experiments/manifests/orb.json",
                "manifest_sha256": manifest_hash,
                "k": 1,
                "test_looks": [
                    {
                        "seq": test_look,
                        "at": "2026-11-29",
                        "manifest_sha256": manifest_hash,
                        "report": "research/experiments/reports/orb-look.md",
                        "report_sha256": "0" * 64,
                    }
                ],
            }
        ]
    }
    registry_path = experiments / "registry.json"
    registry_path.write_text(json.dumps(registry), encoding="utf-8")
    return registry_path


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
    args = [
        "--period",
        "validation",
        "--open-validation",
        "--test-look",
        "1",
        "--request-pause",
        "0",
    ]
    registry = _registered_registry(tmp_path / "repo")

    assert (
        run(
            [*args, "--out", str(first)],
            environ=ENV,
            client_factory=_factory(handler),
            sleep=_no_sleep,
            registry_path=registry,
        )
        == 0
    )
    assert (
        run(
            [*args, "--out", str(second)],
            environ=ENV,
            client_factory=_factory(handler),
            sleep=_no_sleep,
            registry_path=registry,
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
        "--test-look",
        "1",
        "--out",
        str(out),
        "--request-pause",
        "0",
    ]
    registry = _registered_registry(tmp_path / "repo")
    assert (
        run(
            args,
            environ=ENV,
            client_factory=_factory(handler),
            sleep=_no_sleep,
            registry_path=registry,
        )
        == 0
    )
    original_result = (out / "result.json").read_bytes()

    marker = tmp_path / "validation.validation-marker.json"
    first = json.loads(marker.read_text(encoding="utf-8"))
    assert first["run_count"] == 1
    assert first["status"] == "completed"
    assert "warning" not in capsys.readouterr().err

    assert (
        run(
            [*args, "--force-new-run-id"],
            environ=ENV,
            client_factory=_factory(handler),
            sleep=_no_sleep,
            registry_path=registry,
        )
        == 0
    )
    second = json.loads(marker.read_text(encoding="utf-8"))
    assert second["run_count"] == 2
    assert "validation run 2" in capsys.readouterr().err
    assert (out / "result.json").read_bytes() == original_result
    assert len([path for path in tmp_path.glob("validation-*") if path.is_dir()]) == 1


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
            "--test-look",
            "1",
            "--out",
            str(out),
            "--request-pause",
            "0",
        ],
        environ=ENV,
        client_factory=_factory(handler),
        sleep=_no_sleep,
        registry_path=_registered_registry(tmp_path / "repo"),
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


def test_unregistered_validation_look_refuses_before_network(
    tmp_path: Path, capsys
) -> None:
    registry = tmp_path / "registry.json"
    registry.write_text('{"hypotheses": []}', encoding="utf-8")
    code = run(
        [
            "--period",
            "validation",
            "--open-validation",
            "--test-look",
            "1",
            "--out",
            str(tmp_path / "v"),
        ],
        environ=ENV,
        client_factory=_no_client,
        sleep=_no_sleep,
        registry_path=registry,
    )
    assert code == 2
    err = capsys.readouterr().err
    assert "no registered experiment" in err
    assert "hashes.orb_replay_rule_sha256" in err
    assert "seq: 1" in err
    assert not (tmp_path / "v").exists()


def test_validation_excluded_dates_are_exploration_and_not_fetched(
    tmp_path: Path,
) -> None:
    handler, calls = _handler()
    out = tmp_path / "validation"
    exclude = tmp_path / "seen.txt"
    exclude.write_text("2026-10-01\n", encoding="utf-8")
    code = run(
        [
            "--period",
            "validation",
            "--open-validation",
            "--test-look",
            "1",
            "--exclude-dates",
            str(exclude),
            "--out",
            str(out),
            "--request-pause",
            "0",
        ],
        environ=ENV,
        client_factory=_factory(handler),
        sleep=_no_sleep,
        registry_path=_registered_registry(tmp_path / "repo"),
    )
    assert code == 0
    assert calls["n"] == 40
    result = json.loads((out / "result.json").read_text(encoding="utf-8"))
    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    markdown = (out / "report.md").read_text(encoding="utf-8")
    assert result["sessions"] == 40
    assert result["exploration_sessions"] == ["2026-10-01"]
    assert "2026-10-01" not in manifest["sessions"]
    assert manifest["exploration_sessions"] == ["2026-10-01"]
    assert "Exploration dates (excluded from validation)" in markdown


def test_outputs_refuse_overwrite_and_force_uses_new_directory(
    tmp_path: Path, capsys
) -> None:
    handler, _ = _handler()
    out = tmp_path / "tuning"
    args = ["--period", "tuning", "--out", str(out), "--request-pause", "0"]
    assert (
        run(args, environ=ENV, client_factory=_factory(handler), sleep=_no_sleep) == 0
    )
    original = (out / "result.json").read_bytes()
    assert run(args, environ=ENV, client_factory=_no_client, sleep=_no_sleep) == 2
    assert "output already exists" in capsys.readouterr().err
    assert (out / "result.json").read_bytes() == original

    file_out = tmp_path / "existing-file"
    file_out.write_text("preserve", encoding="utf-8")
    assert (
        run(
            ["--period", "tuning", "--out", str(file_out)],
            environ=ENV,
            client_factory=_no_client,
            sleep=_no_sleep,
        )
        == 2
    )
    assert file_out.read_text(encoding="utf-8") == "preserve"

    code = run(
        [*args, "--force-new-run-id"],
        environ=ENV,
        client_factory=_factory(handler),
        sleep=_no_sleep,
    )
    assert code == 0
    new_dirs = [path for path in tmp_path.iterdir() if path.is_dir() and path != out]
    assert len(new_dirs) == 1
    assert (out / "result.json").read_bytes() == original
    assert (new_dirs[0] / "result.json").exists()


def test_invalid_validation_marker_fails_closed_and_writer_is_atomic(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "validation"
    marker = report.marker_path(out)
    marker.write_text("{partial", encoding="utf-8")
    with pytest.raises(ValueError, match="unreadable or invalid"):
        report.open_validation_marker(out)
    assert marker.read_text(encoding="utf-8") == "{partial"

    real_replace = report.os.replace
    observed = {"temporary_exists": False}

    def replace(source, destination):
        observed["temporary_exists"] = Path(source).exists()
        real_replace(source, destination)

    monkeypatch.setattr(report.os, "replace", replace)
    report._write_marker(marker, out.name, 1, "started")
    assert observed["temporary_exists"]
    saved = json.loads(marker.read_text(encoding="utf-8"))
    assert saved["run_count"] == 1
    original = marker.read_bytes()

    def fail_replace(source, destination):
        raise OSError("simulated rename failure")

    monkeypatch.setattr(report.os, "replace", fail_replace)
    with pytest.raises(OSError, match="simulated rename failure"):
        report._write_marker(marker, out.name, 2, "completed")
    assert marker.read_bytes() == original
    assert not list(tmp_path.glob(f".{marker.name}.*"))


def test_unreadable_validation_marker_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out = tmp_path / "validation"
    marker = report.marker_path(out)
    marker.write_text(
        json.dumps(
            {
                "schema": report.MARKER_SCHEMA,
                "output": out.name,
                "run_count": 1,
                "status": "completed",
                "updated_at": "2026-11-29T00:00:00+00:00",
            }
        ),
        encoding="utf-8",
    )
    read_text = Path.read_text

    def unreadable(path: Path, *args, **kwargs):
        if path == marker:
            raise PermissionError("denied")
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", unreadable)
    with pytest.raises(ValueError, match="unreadable or invalid"):
        report.open_validation_marker(out)


def test_bar_parser_is_used_by_the_fake_transport_shape() -> None:
    # The fixture rows the CLI tests send must parse as Alpaca bars.
    # The transport parses JSON with parse_float=Decimal; mirror that here.
    row = json.loads(
        json.dumps(_session_rows(date(2026, 6, 1))[10]), parse_float=Decimal
    )
    bar = parse_bar(row)
    assert bar.start.astimezone(ET).strftime("%H:%M") == "09:40"
