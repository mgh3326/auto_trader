"""CLI end to end on a mock transport: gates, marker, outputs, failures (no network)."""

from __future__ import annotations

import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx
import pytest

from research.orb_replay import cli as cli_module
from research.orb_replay import report
from research.orb_replay.cli import (
    DEFAULT_SYMBOLS,
    PERIODS,
    REPO_ROOT,
    run,
)
from research.orb_replay.fetch import KEY_ENV, SECRET_ENV, parse_bar
from research.orb_replay.rules import ET
from research.orb_replay.sessions import xnys_sessions

ENV = {KEY_ENV: "key-sentinel", SECRET_ENV: "secret-sentinel"}


def _registered_registry(
    root: Path,
    *,
    test_looks: tuple[int, ...] = (1,),
    symbols: tuple[str, ...] = DEFAULT_SYMBOLS,
    excluded_dates: tuple[str, ...] = (),
    bad_report_hash: bool = False,
    bad_session_hash: bool = False,
) -> Path:
    """Build a registry fixture pinned to the checked-in replay rule source."""
    experiments = root / "research" / "experiments"
    manifests = experiments / "manifests"
    manifests.mkdir(parents=True, exist_ok=True)
    rule_hash = hashlib.sha256(
        (Path(report.__file__).with_name("rules.py")).read_bytes()
    ).hexdigest()
    sessions = xnys_sessions(*PERIODS["validation"])
    exclusions = tuple(date.fromisoformat(value) for value in excluded_dates)

    def digest(value: Any) -> str:
        encoded = json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    sample_hashes = {
        "orb_replay_sessions_sha256": digest([day.isoformat() for day in sessions]),
        "orb_replay_symbols_sha256": digest(sorted(symbols)),
        "orb_replay_excluded_dates_sha256": digest(
            [day.isoformat() for day in sorted(exclusions)]
        ),
    }
    if bad_session_hash:
        sample_hashes["orb_replay_sessions_sha256"] = digest(["1900-01-01"])
    manifest = {
        "hashes": {
            "orb_replay_rule_sha256": rule_hash,
            **sample_hashes,
        }
    }
    manifest_path = manifests / "orb.json"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    canonical = json.dumps(
        manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    manifest_hash = hashlib.sha256(canonical).hexdigest()
    reports = experiments / "reports"
    reports.mkdir(parents=True, exist_ok=True)
    look_rows = []
    for seq in test_looks:
        report_path = reports / f"orb-look-{seq}.md"
        report_path.write_text(
            f"> **Experiment-Manifest-Sha256**: {manifest_hash}\n"
            "- `Experiment-Test-Look`: yes\n",
            encoding="utf-8",
        )
        report_hash = hashlib.sha256(report_path.read_bytes()).hexdigest()
        look_rows.append(
            {
                "seq": seq,
                "at": "2026-11-29",
                "manifest_sha256": manifest_hash,
                "report": f"research/experiments/reports/{report_path.name}",
                "report_sha256": "0" * 64 if bad_report_hash else report_hash,
            }
        )
    registry = {
        "hypotheses": [
            {
                "id": "ORB-7197",
                "manifest": "research/experiments/manifests/orb.json",
                "manifest_sha256": manifest_hash,
                "k": len(look_rows),
                "test_looks": look_rows,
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

    capital = result["daily_capital"]
    assert capital["allocation"] == {"NVDA": "0.5000", "QQQ": "0.5000"}
    assert capital["sample"]["common_complete_sessions"] == 0
    assert capital["sample"]["missing_common_fraction"] == "1.0000"
    assert capital["decision"]["hold_for_missing_common_sessions"] is True
    assert capital["sample_size_plan"] is None

    manifest = json.loads((out / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["symbols"]["NVDA"]["fetched_bars"] == 31 * 85
    assert manifest["symbols"]["QQQ"]["fetched_bars"] == 0
    assert len(manifest["symbols"]["NVDA"]["days"]) == 85
    assert (
        (out / "report.md")
        .read_text(encoding="utf-8")
        .startswith("# ORB 1-bar vs 2-bar replay")
    )
    assert "Daily-capital portfolio and paired H2" in (out / "report.md").read_text(
        encoding="utf-8"
    )
    assert not (tmp_path / "tuning.validation-marker.json").exists()


def test_rerun_on_the_same_bars_is_byte_identical(tmp_path: Path) -> None:
    handler, _ = _handler()
    first, second = tmp_path / "a", tmp_path / "b"
    args = ["--period", "tuning", "--request-pause", "0"]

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
        "--test-look",
        "1",
        "--out",
        str(out),
        "--request-pause",
        "0",
    ]
    registry = _registered_registry(tmp_path / "repo", test_looks=(1, 2))
    assert (
        run(
            args,
            environ=ENV,
            client_factory=_factory(handler),
            sleep=_no_sleep,
            registry_path=registry,
            claim_dir=tmp_path / "claims",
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
            [*args, "--test-look", "2", "--force-new-run-id"],
            environ=ENV,
            client_factory=_factory(handler),
            sleep=_no_sleep,
            registry_path=registry,
            claim_dir=tmp_path / "claims",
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
        claim_dir=tmp_path / "claims",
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
    repo = tmp_path / "repo"
    repo.mkdir()
    registry = repo / "registry.json"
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


def test_registered_report_must_match_its_digest_and_look_markers(
    tmp_path: Path, capsys
) -> None:
    registry = _registered_registry(tmp_path / "repo", bad_report_hash=True)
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
        claim_dir=tmp_path / "claims",
    )
    assert code == 2
    assert "report digest mismatch" in capsys.readouterr().err
    assert not list((tmp_path / "claims").glob("*.json"))


def test_missing_credentials_do_not_consume_a_validation_look(
    tmp_path: Path, capsys
) -> None:
    registry = _registered_registry(tmp_path / "repo")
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
        environ={},
        client_factory=_no_client,
        sleep=_no_sleep,
        registry_path=registry,
        claim_dir=tmp_path / "claims",
    )
    assert code == 2
    assert "missing" in capsys.readouterr().err
    assert not list((tmp_path / "claims").glob("*.json"))


def test_unmatched_rule_manifest_does_not_hide_a_later_registered_look(
    tmp_path: Path,
) -> None:
    registry_path = _registered_registry(tmp_path / "repo")
    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    valid = registry["hypotheses"][0]
    registry["hypotheses"].insert(
        0,
        {
            **valid,
            "id": "ORB-7197-earlier",
            "k": 0,
            "test_looks": [],
        },
    )
    registry_path.write_text(json.dumps(registry), encoding="utf-8")
    from research.orb_replay.cli import _require_registered_look

    registered = _require_registered_look(registry_path, tmp_path / "repo", test_look=1)
    assert registered.hypothesis_id == "ORB-7197"


def test_validation_sample_must_match_registered_dates_symbols_and_exclusions(
    tmp_path: Path, capsys
) -> None:
    registry = _registered_registry(tmp_path / "repo-symbols")
    code = run(
        [
            "--period",
            "validation",
            "--open-validation",
            "--test-look",
            "1",
            "--symbols",
            "NVDA",
            "--out",
            str(tmp_path / "symbols-out"),
        ],
        environ=ENV,
        client_factory=_no_client,
        sleep=_no_sleep,
        registry_path=registry,
        claim_dir=tmp_path / "symbols-claims",
    )
    assert code == 2
    assert "orb_replay_symbols_sha256" in capsys.readouterr().err
    assert not list((tmp_path / "symbols-claims").glob("*.json"))

    registry = _registered_registry(
        tmp_path / "repo-exclusions", excluded_dates=("2026-10-01",)
    )
    code = run(
        [
            "--period",
            "validation",
            "--open-validation",
            "--test-look",
            "1",
            "--out",
            str(tmp_path / "dates-out"),
        ],
        environ=ENV,
        client_factory=_no_client,
        sleep=_no_sleep,
        registry_path=registry,
        claim_dir=tmp_path / "dates-claims",
    )
    assert code == 2
    assert "orb_replay_excluded_dates_sha256" in capsys.readouterr().err
    assert not list((tmp_path / "dates-claims").glob("*.json"))

    registry = _registered_registry(tmp_path / "repo-sessions", bad_session_hash=True)
    code = run(
        [
            "--period",
            "validation",
            "--open-validation",
            "--test-look",
            "1",
            "--out",
            str(tmp_path / "sessions-out"),
        ],
        environ=ENV,
        client_factory=_no_client,
        sleep=_no_sleep,
        registry_path=registry,
        claim_dir=tmp_path / "sessions-claims",
    )
    assert code == 2
    assert "orb_replay_sessions_sha256" in capsys.readouterr().err
    assert not list((tmp_path / "sessions-claims").glob("*.json"))


def test_validation_look_cannot_be_reused_with_a_different_output(
    tmp_path: Path, capsys
) -> None:
    handler, calls = _handler()
    registry = _registered_registry(tmp_path / "repo")
    claim_dir = tmp_path / "claims"
    args = [
        "--period",
        "validation",
        "--open-validation",
        "--test-look",
        "1",
        "--request-pause",
        "0",
    ]
    assert (
        run(
            [*args, "--out", str(tmp_path / "first")],
            environ=ENV,
            client_factory=_factory(handler),
            sleep=_no_sleep,
            registry_path=registry,
            claim_dir=claim_dir,
        )
        == 0
    )
    seen = calls["n"]
    code = run(
        [*args, "--out", str(tmp_path / "second")],
        environ=ENV,
        client_factory=_no_client,
        sleep=_no_sleep,
        registry_path=registry,
        claim_dir=claim_dir,
    )
    assert code == 2
    assert "already claimed and cannot be replayed" in capsys.readouterr().err
    assert calls["n"] == seen
    assert not (tmp_path / "second").exists()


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
        registry_path=_registered_registry(
            tmp_path / "repo", excluded_dates=("2026-10-01",)
        ),
        claim_dir=tmp_path / "claims",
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
    leftovers = list(tmp_path.glob(f".{marker.name}.*"))
    assert leftovers == [tmp_path / f".{marker.name}.lock"]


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


def test_marker_allocations_serialize_and_stale_completion_does_not_regress(
    tmp_path: Path,
) -> None:
    out = tmp_path / "validation"
    first = report.open_validation_marker(out)
    second = report.open_validation_marker(out)
    assert (first, second) == (1, 2)
    with ThreadPoolExecutor(max_workers=4) as pool:
        later = list(pool.map(lambda _: report.open_validation_marker(out), range(8)))
    assert sorted(later) == list(range(3, 11))
    latest = max(later)
    report.close_validation_marker(out, first, "completed")
    marker_path = report.marker_path(out)
    current = json.loads(marker_path.read_text(encoding="utf-8"))
    assert current["run_count"] == latest
    assert current["status"] == "started"
    report.close_validation_marker(out, second, "completed")
    current = json.loads(marker_path.read_text(encoding="utf-8"))
    assert current["run_count"] == latest
    assert current["status"] == "started"
    report.close_validation_marker(out, latest, "completed")
    current = json.loads(marker_path.read_text(encoding="utf-8"))
    assert current["run_count"] == latest
    assert current["status"] == "completed"


def test_bar_parser_is_used_by_the_fake_transport_shape() -> None:
    # The fixture rows the CLI tests send must parse as Alpaca bars.
    # The transport parses JSON with parse_float=Decimal; mirror that here.
    row = json.loads(
        json.dumps(_session_rows(date(2026, 6, 1))[10]), parse_float=Decimal
    )
    bar = parse_bar(row)
    assert bar.start.astimezone(ET).strftime("%H:%M") == "09:40"


def test_long_confirmatory_cli_is_not_exposed(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as caught:
        run(["--period", "confirmatory", "--out", str(tmp_path / "out")])

    assert caught.value.code == 2


def test_shadow_refuses_before_start_without_credentials_or_network(
    tmp_path: Path,
) -> None:
    result = run(
        ["--period", "shadow", "--out", str(tmp_path / "shadow")],
        today=date(2026, 12, 6),
        repo_root=REPO_ROOT,
        environ={},
        client_factory=_no_client,
    )

    assert result == 2
    assert not (tmp_path / "shadow").exists()


def test_shadow_rejects_finalization_without_registered_look_before_credentials(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    registry = repo / "registry.json"
    registry.write_text(json.dumps({"hypotheses": []}), encoding="utf-8")
    result = run(
        [
            "--period",
            "shadow",
            "--finalize-shadow",
            "--out",
            str(tmp_path / "shadow"),
        ],
        today=date(2026, 12, 7),
        repo_root=repo,
        registry_path=registry,
        environ={},
        client_factory=_no_client,
    )

    assert result == 2
    assert "HK-7245-ORB is not registered" in capsys.readouterr().err


def test_shadow_missing_credentials_does_not_claim_the_final_look(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    claims = tmp_path / "claims"
    result = run(
        ["--period", "shadow", "--finalize-shadow", "--out", str(tmp_path / "final")],
        today=date(2027, 2, 1),
        environ={},
        client_factory=_no_client,
        claim_dir=claims,
    )

    assert result == 2
    assert "missing environment variables" in capsys.readouterr().err
    assert not claims.exists()


def test_shadow_not_ready_does_not_claim_the_final_look(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        day = datetime.fromisoformat(request.url.params["start"]).astimezone(ET).date()
        return httpx.Response(
            200,
            json={
                "bars": {symbol: _shadow_rows(day) for symbol in DEFAULT_SYMBOLS},
                "next_page_token": None,
            },
        )

    claims = tmp_path / "claims"
    result = run(
        [
            "--period",
            "shadow",
            "--finalize-shadow",
            "--request-pause",
            "0",
            "--out",
            str(tmp_path / "final"),
        ],
        today=date(2026, 12, 7),
        environ=ENV,
        client_factory=_factory(handler),
        sleep=_no_sleep,
        claim_dir=claims,
    )

    assert result == 2
    assert not claims.exists()
    assert not (tmp_path / "final").exists()
    assert not (tmp_path / "final.shadow-input.json").exists()


def test_shadow_finalization_scores_only_frozen_common_dates_and_survives_n2_trades(
    tmp_path: Path,
) -> None:
    missing_day = date(2026, 12, 7)

    def handler(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        if request.url.path.endswith("/v2/stocks/bars"):
            day = datetime.fromisoformat(params["start"]).astimezone(ET).date()
            symbols = params["symbols"].split(",")
            if day == missing_day:
                symbols.remove("NVDA")
            return httpx.Response(
                200,
                json={
                    "bars": {symbol: _shadow_rows(day) for symbol in symbols},
                    "next_page_token": None,
                },
            )
        assert request.url.path.endswith("/v2/stocks/quotes")
        return httpx.Response(
            200, json={"quotes": {params["symbols"]: []}, "next_page_token": None}
        )

    out = tmp_path / "final"
    claims = tmp_path / "claims"
    result = run(
        [
            "--period",
            "shadow",
            "--finalize-shadow",
            "--request-pause",
            "0",
            "--out",
            str(out),
        ],
        today=date(2027, 3, 1),
        environ=ENV,
        client_factory=_factory(handler),
        sleep=_no_sleep,
        claim_dir=claims,
    )

    assert result == 0
    payload = json.loads((out / "result.json").read_text(encoding="utf-8"))
    assert payload["sessions"] == 41
    assert payload["daily_capital"]["sample"]["common_complete_sessions"] == 40
    assert payload["daily_capital"]["sample"]["scheduled_sessions"] == 41
    assert "n2_adoptable_on_h2_alone" not in payload["daily_capital"]["decision"]
    assert "H1" not in payload["daily_capital"]["decision"]
    assert payload["experiment"]["test_look"] == 1
    assert payload["experiment"]["cumulative_k"] == 1
    qqq_n1 = next(
        row for row in payload["results"] if row["symbol"] == "QQQ" and row["n"] == 1
    )
    assert len(qqq_n1["trades"]) == 40
    assert all(
        trade["session_date"] != missing_day.isoformat() for trade in qqq_n1["trades"]
    )
    markdown = (out / "report.md").read_text(encoding="utf-8")
    assert "Experiment-Manifest-Sha256:" in markdown
    assert "Experiment-Test-Look: yes" in markdown
    assert "detection target: +7 bp/day" in markdown
    assert "decision threshold: +2 bp/day after costs" in markdown
    assert "adoptable on H2 alone" not in markdown
    assert list(claims.glob("*.json"))


def test_shadow_finalization_drops_n1_trades_from_noncommon_sessions(
    tmp_path: Path,
) -> None:
    missing_day = date(2026, 12, 7)

    def handler(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        if request.url.path.endswith("/v2/stocks/bars"):
            day = datetime.fromisoformat(params["start"]).astimezone(ET).date()
            symbols = params["symbols"].split(",")
            if day == missing_day:
                symbols.remove("NVDA")
            return httpx.Response(
                200,
                json={
                    "bars": {symbol: _session_rows(day) for symbol in symbols},
                    "next_page_token": None,
                },
            )
        return httpx.Response(
            200, json={"quotes": {params["symbols"]: []}, "next_page_token": None}
        )

    out = tmp_path / "final"
    result = run(
        [
            "--period",
            "shadow",
            "--finalize-shadow",
            "--request-pause",
            "0",
            "--out",
            str(out),
        ],
        today=date(2027, 3, 1),
        environ=ENV,
        client_factory=_factory(handler),
        sleep=_no_sleep,
        claim_dir=tmp_path / "claims",
    )

    assert result == 0
    payload = json.loads((out / "result.json").read_text(encoding="utf-8"))
    assert payload["sessions"] == 41
    assert payload["daily_capital"]["sample"]["common_complete_sessions"] == 40
    qqq_n1 = next(
        row for row in payload["results"] if row["symbol"] == "QQQ" and row["n"] == 1
    )
    assert len(qqq_n1["trades"]) == 40
    assert all(
        trade["session_date"] != missing_day.isoformat() for trade in qqq_n1["trades"]
    )


def test_shadow_terminal_report_has_descriptive_verdict_without_adoption_language(
    tmp_path: Path,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        if request.url.path.endswith("/v2/stocks/bars"):
            day = datetime.fromisoformat(params["start"]).astimezone(ET).date()
            rows = _session_rows(day)
            for row in rows:
                stamp = datetime.fromisoformat(row["t"]).astimezone(ET)
                if stamp.hour == 9 and stamp.minute == 40:
                    row["c"] = 99.0
            return httpx.Response(
                200,
                json={
                    "bars": dict.fromkeys(params["symbols"].split(","), rows),
                    "next_page_token": None,
                },
            )
        return httpx.Response(
            200, json={"quotes": {params["symbols"]: []}, "next_page_token": None}
        )

    out = tmp_path / "final"
    result = run(
        [
            "--period",
            "shadow",
            "--finalize-shadow",
            "--request-pause",
            "0",
            "--out",
            str(out),
        ],
        today=date(2027, 3, 1),
        environ=ENV,
        client_factory=_factory(handler),
        sleep=_no_sleep,
        claim_dir=tmp_path / "claims",
    )

    assert result == 0
    payload = json.loads((out / "result.json").read_text(encoding="utf-8"))
    decision = payload["daily_capital"]["decision"]
    assert "n2_adoptable_on_h2_alone" not in decision
    assert "H1_descriptive" in decision
    assert "H2_descriptive" in decision
    markdown = (out / "report.md").read_text(encoding="utf-8")
    assert "adoptable on H2 alone" not in markdown
    assert "detection target: +7 bp/day" in markdown
    assert "decision threshold: +2 bp/day after costs" in markdown


def _shadow_rows(day: date) -> list[dict[str, Any]]:
    rows = _session_rows(day)
    for row in rows:
        stamp = datetime.fromisoformat(row["t"]).astimezone(ET)
        minute = stamp.hour * 60 + stamp.minute
        if minute in {9 * 60 + 40, 9 * 60 + 41}:
            row["c"] = 101.0
            row["h"] = 101.5
        if minute == 9 * 60 + 42:
            row["o"] = 100.0
        if minute == 10 * 60:
            row["o"] = 101.0
    return rows


def test_shadow_interim_writes_operations_only_without_replaying_signals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/v2/stocks/bars")
        return httpx.Response(200, json={"bars": {}, "next_page_token": None})

    def reject_replay(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("interim shadow must not evaluate signals or P&L")

    monkeypatch.setattr(cli_module, "replay_symbol", reject_replay)
    out = tmp_path / "shadow-ops"
    result = run(
        ["--period", "shadow", "--request-pause", "0", "--out", str(out)],
        today=date(2026, 12, 7),
        environ=ENV,
        client_factory=_factory(handler),
        sleep=_no_sleep,
    )

    assert result == 0
    payload = json.loads((out / "operations.json").read_text(encoding="utf-8"))
    assert payload["pnl_evaluated"] is False
    assert "daily_capital" not in payload


def test_registered_shadow_look_pins_the_manifest_and_all_replay_code_hashes() -> None:
    registered = cli_module._require_shadow_look(
        REPO_ROOT / "research/experiments/registry.json", REPO_ROOT
    )

    assert registered.hypothesis_id == "HK-7245-ORB"
    assert registered.test_look == 1
