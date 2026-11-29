"""Pre-registration pins, import boundary, and CLI refusal paths (no network, no corpus)."""

from __future__ import annotations

import ast
import hashlib
import json
import subprocess
import sys
from datetime import date
from pathlib import Path

import pytest

from research.us_earnings_gap import constants as C
from research.us_earnings_gap import fetch
from research.us_earnings_gap.cli import main
from research.us_intraday_corpus import loader

ROOT = Path(__file__).resolve().parents[3]
PKG = ROOT / "research" / "us_earnings_gap"
MANIFEST = (
    ROOT / "research" / "experiments" / "manifests" / "hk-7300-us-earnings-gap.json"
)
REGISTRY = ROOT / "research" / "experiments" / "registry.json"


def _canonical_sha(obj: object) -> str:
    text = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# --- pre-registration pins -----------------------------------------------------


def test_manifest_pins_match_constants():
    m = json.loads(MANIFEST.read_text(encoding="utf-8"))
    assert m["splits"]["purge_sessions"] == 1
    assert m["splits"]["gap_sessions"] == 5
    assert m["splits"]["test"]["period"] == ["2025-01-01", "2026-07-31"]
    assert m["splits"]["folds"][0]["validate"][1] == C.EXPLORATION_END.isoformat()
    assert float(m["metrics"]["alpha"]) == C.ALPHA
    assert float(m["metrics"]["delta_min"]) == C.DELTA_MIN_PER_TRADE
    assert m["seeds"] == [C.BOOTSTRAP_SEED]
    assert m["costs_fills"]["cost_table"].startswith("round-trip bp 0, 10, 25")
    assert m["tuning_budget"]["max_configurations"] == 1 + len(C.THETA_SENSITIVITY)
    assert m["labels"][0]["horizon_sessions"] == 1
    assert m["cumulative_k"] == {"prior_k": 0, "source": "registry"}


def test_manifest_pins_the_constants_module_bytes():
    m = json.loads(MANIFEST.read_text(encoding="utf-8"))
    contract = hashlib.sha256((PKG / "constants.py").read_bytes()).hexdigest()
    assert m["hashes"]["evaluation_contract_sha256"] == contract, (
        "constants.py changed after registration: bump the manifest version and register a new hash"
    )


def test_registry_entry_hash_is_the_manifest_canonical_hash():
    registry = json.loads(REGISTRY.read_text(encoding="utf-8"))
    entry = next(
        h for h in registry["hypotheses"] if h["id"] == "HK-7300-us-earnings-gap"
    )
    manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
    assert entry["manifest_sha256"] == _canonical_sha(manifest)
    assert entry["k"] == 0 and entry["test_looks"] == []
    assert entry["markets"] == ["us"]


# --- import boundary ----------------------------------------------------------


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module)
    return names


ALLOWED_THIRD_PARTY_ROOTS = {
    "pyarrow",
    "pandas",
    "exchange_calendars",
    "app.core.symbol",
    "research.us_intraday_corpus",
}
ALLOWED_APP_MODULES = {
    "app.core.symbol",
    "app.services.benzinga_calendars.client",
    "app.services.benzinga_http",
}


def test_package_imports_only_the_allowed_surfaces():
    for path in PKG.glob("*.py"):
        for name in _imports(path):
            if name.split(".")[0] in sys.stdlib_module_names or name == "__future__":
                continue
            if name.startswith("research.us_earnings_gap") or name.startswith("."):
                continue
            if name in ALLOWED_APP_MODULES or any(
                name == root or name.startswith(root + ".")
                for root in ALLOWED_THIRD_PARTY_ROOTS
            ):
                continue
            pytest.fail(
                f"{path.name} imports {name!r}, which is outside the study boundary"
            )


def test_importing_the_fetch_path_loads_no_execution_or_db_modules():
    code = (
        "import sys, research.us_earnings_gap.cli as c, research.us_earnings_gap.corpus;"
        "bad=[m for m in sys.modules if any(f in m for f in ('brokers','order_proposals','execution_ledger','sqlalchemy','scheduler','taskiq','prefect'))];"
        "print(','.join(sorted(bad)))"
    )
    out = subprocess.run(
        [sys.executable, "-c", code],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout.strip() == ""


# --- CLI refusals ---------------------------------------------------------------


def test_run_refuses_without_the_survivorship_flag(tmp_path, capsys):
    (tmp_path / "s.txt").write_text("AAA\n")
    (tmp_path / "b.json").write_text('{"snapshots": []}')
    (tmp_path / "s.json").write_text('{"filings": []}')
    rc = main(
        [
            "run",
            "--corpus-root",
            str(tmp_path),
            "--symbols-file",
            str(tmp_path / "s.txt"),
            "--benzinga",
            str(tmp_path / "b.json"),
            "--sec",
            str(tmp_path / "s.json"),
            "--out",
            str(tmp_path / "out.json"),
        ]
    )
    assert rc == 2
    assert "survivorship" in capsys.readouterr().err.lower()
    assert not (tmp_path / "out.json").exists()


def test_run_refuses_a_window_into_the_holdout_before_reading_data(tmp_path):
    (tmp_path / "s.txt").write_text("AAA\n")
    (tmp_path / "b.json").write_text('{"snapshots": []}')
    (tmp_path / "s.json").write_text('{"filings": []}')
    with pytest.raises(loader.HoldoutAccessDenied):
        main(
            [
                "run",
                "--corpus-root",
                str(tmp_path),
                "--symbols-file",
                str(tmp_path / "s.txt"),
                "--benzinga",
                str(tmp_path / "b.json"),
                "--sec",
                str(tmp_path / "s.json"),
                "--end",
                "2025-03-01",
                "--out",
                str(tmp_path / "out.json"),
                "--acknowledge-survivorship-bias",
            ]
        )


def test_fetch_benzinga_without_a_key_exits_2_and_names_only_the_variable(
    monkeypatch, tmp_path, capsys
):
    monkeypatch.delenv("BENZINGA_API_KEY", raising=False)
    monkeypatch.setenv("BENZINGA_CALENDARS_ENABLED", "true")
    rc = main(["fetch-benzinga", "--out", str(tmp_path / "b.json")])
    err = capsys.readouterr().err
    assert rc == 2
    assert "BENZINGA_API_KEY" in err
    assert not (tmp_path / "b.json").exists()


def test_fetch_sec_without_a_user_agent_exits_2(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("SEC_EDGAR_USER_AGENT", raising=False)
    (tmp_path / "s.txt").write_text("AAA\n")
    rc = main(
        [
            "fetch-sec",
            "--symbols-file",
            str(tmp_path / "s.txt"),
            "--out",
            str(tmp_path / "s.json"),
        ]
    )
    assert rc == 2
    assert "SEC_EDGAR_USER_AGENT" in capsys.readouterr().err
    assert not (tmp_path / "s.json").exists()


def test_sec_fetch_refuses_any_host_other_than_sec():
    with pytest.raises(fetch.SecFetchError):
        fetch._get_json("https://example.com/submissions.json", "agent/1.0")
    with pytest.raises(fetch.SecFetchError):
        fetch._get_json(
            "http://data.sec.gov/submissions/CIK0000000001.json", "agent/1.0"
        )


def test_check_inputs_hashes_without_touching_the_corpus(tmp_path, capsys):
    f = tmp_path / "x.txt"
    f.write_text("AAA\n")
    assert main(["check-inputs", "--symbols-file", str(f)]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["symbols_file"]["sha256"] == hashlib.sha256(b"AAA\n").hexdigest()


def test_year_windows_cover_the_exploration_window_exactly():
    windows = fetch._year_windows(date(2016, 1, 1), date(2024, 12, 31))
    assert len(windows) == 9
    assert windows[0] == (date(2016, 1, 1), date(2016, 12, 31))
    assert windows[-1] == (date(2024, 1, 1), date(2024, 12, 31))


@pytest.mark.parametrize("gate_value", [None, "", "1", "TRUE", "yes"])
def test_fetch_benzinga_refuses_unless_the_calendar_gate_is_exactly_true(
    monkeypatch, tmp_path, capsys, gate_value
):
    """The default-off gate is checked before the key is read and before the client exists."""
    import app.services.benzinga_calendars.client as bz_client

    constructed: list[object] = []

    class _Recorder:
        def __init__(self, *args, **kwargs):
            constructed.append(args or kwargs)

    monkeypatch.setattr(bz_client, "BenzingaCalendarClient", _Recorder)
    monkeypatch.setenv("BENZINGA_API_KEY", "not-a-real-key")
    if gate_value is None:
        monkeypatch.delenv("BENZINGA_CALENDARS_ENABLED", raising=False)
    else:
        monkeypatch.setenv("BENZINGA_CALENDARS_ENABLED", gate_value)

    rc = main(["fetch-benzinga", "--out", str(tmp_path / "b.json")])

    assert rc == 2
    assert constructed == []
    assert not (tmp_path / "b.json").exists()
    assert "BENZINGA_CALENDARS_ENABLED" in capsys.readouterr().err
