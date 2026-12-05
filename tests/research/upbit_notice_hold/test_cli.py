import asyncio
import hashlib
import json
import sys
from types import ModuleType, SimpleNamespace

import pytest

from research.upbit_notice_hold import cli


def _registered_cli_fixture(
    tmp_path,
    monkeypatch,
    snapshot_bytes,
    *,
    registered_snapshot_sha256=None,
    registry_status="running",
):
    root = tmp_path / "repo"
    manifest_path = root / "manifest.json"
    report_path = root / "report.md"
    manifest = {
        "status": "sealed",
        "hashes": {
            "dataset_manifest": {
                "snapshot_sha256": registered_snapshot_sha256
                or hashlib.sha256(snapshot_bytes).hexdigest()
            }
        },
        "splits": {
            "test": {
                "period": {
                    "start": "2024-01-01T00:00:00Z",
                    "end": "2025-01-01T00:00:00Z",
                }
            }
        },
    }
    manifest_path.parent.mkdir(parents=True)
    manifest_bytes = json.dumps(
        manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode()
    manifest_path.write_bytes(manifest_bytes)
    report_path.write_bytes(b"registered report\n")
    manifest_hash = hashlib.sha256(manifest_bytes).hexdigest()
    report_hash = hashlib.sha256(report_path.read_bytes()).hexdigest()
    registry_path = root / "registry.json"
    registry_path.write_text(
        json.dumps(
            {
                "hypotheses": [
                    {
                        "id": cli.HYPOTHESIS_ID,
                        "status": registry_status,
                        "k": 1,
                        "manifest": "manifest.json",
                        "manifest_sha256": manifest_hash,
                        "test_looks": [
                            {
                                "seq": 1,
                                "manifest_sha256": manifest_hash,
                                "report": "report.md",
                                "report_sha256": report_hash,
                            }
                        ],
                    }
                ]
            }
        )
    )
    monkeypatch.setattr(cli, "ROOT", root)
    monkeypatch.setattr(cli, "REGISTRY_PATH", registry_path)
    snapshot_path = root / "snapshot.json"
    snapshot_path.write_bytes(snapshot_bytes)
    return snapshot_path


def _snapshot(*, decision_at="2024-06-01T00:00:00Z", net_return="0.1"):
    return json.dumps(
        {
            "look": 1,
            "window": {
                "start": "2024-01-01T00:00:00Z",
                "end": "2025-01-01T00:00:00Z",
            },
            "collector_start_at": "2024-01-01T00:00:00Z",
            "coverage_windows": [
                {
                    "start_at": "2024-01-01T00:00:00Z",
                    "end_at": "2025-01-01T00:00:00Z",
                }
            ],
            "notices": [],
            "candidates": [
                {
                    "candidate_id": "c1",
                    "symbol": "KRW-BTC",
                    "decision_at": decision_at,
                    "family": "existing",
                    "config_id": "fixed",
                    "net_return": net_return,
                    "horizon_bars": 1,
                    "matched_price_control": False,
                }
            ],
        },
        separators=(",", ":"),
    ).encode()


def test_cli_requires_explicit_read_only_preflight():
    with pytest.raises(SystemExit) as exc:
        cli.main([])
    assert exc.value.code == 2


def test_preflight_cli_reports_catalog_only_and_k_zero(monkeypatch, capsys):
    async def fake_preflight():
        return {
            "ready_for_registered_read": True,
            "mode": "catalog_preflight_read_only",
            "registry_k": 0,
            "test_window_opened": False,
        }

    monkeypatch.setattr(cli, "_preflight", fake_preflight)
    assert cli.main(["--preflight"]) == 0
    assert '"test_window_opened": false' in capsys.readouterr().out


def test_preflight_opens_read_only_transaction_and_reads_catalog_names(monkeypatch):
    calls = []

    class Context:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

    class Session(Context):
        def begin(self):
            return Context()

        async def execute(self, statement, _params=None):
            calls.append(str(statement))
            if "to_regclass" in str(statement):
                return [
                    SimpleNamespace(name=name, present=True)
                    for name in cli.REQUIRED_TABLES
                ]
            return []

    db_module = ModuleType("app.core.db")
    db_module.AsyncSessionLocal = Session
    monkeypatch.setitem(sys.modules, "app.core.db", db_module)

    payload = asyncio.run(cli._preflight())

    assert calls[0] == "SET TRANSACTION READ ONLY"
    assert "to_regclass" in calls[1]
    assert "SELECT *" not in calls[1]
    assert payload["ready_for_registered_read"] is True
    assert payload["test_window_opened"] is False


def test_preflight_returns_two_when_required_source_is_missing(monkeypatch, capsys):
    async def fake_preflight():
        present = False
        return {
            "ready_for_registered_read": present,
            "mode": "catalog_preflight_read_only",
            "tables": {"research.upbit_shadow_candidates": present},
        }

    monkeypatch.setattr(cli, "_preflight", fake_preflight)
    assert cli.main(["--preflight"]) == 2
    assert '"ready_for_registered_read": false' in capsys.readouterr().out


def test_unregistered_look_is_rejected_before_input_file_is_opened(
    tmp_path, monkeypatch, capsys
):
    registry_path = tmp_path / "registry.json"
    registry_path.write_text(
        json.dumps(
            {
                "hypotheses": [
                    {
                        "id": cli.HYPOTHESIS_ID,
                        "status": "draft",
                        "k": 0,
                        "test_looks": [],
                    }
                ]
            }
        )
    )
    monkeypatch.setattr(cli, "REGISTRY_PATH", registry_path)
    missing_input = tmp_path / "sealed-window-must-not-be-read.json"

    assert cli.main(["--input-json", str(missing_input), "--look", "1"]) == 2
    assert '"error": "ValueError"' in capsys.readouterr().out
    assert not missing_input.exists()


def test_registered_draft_look_with_sealed_manifest_is_evaluable(tmp_path, monkeypatch):
    snapshot_path = _registered_cli_fixture(
        tmp_path, monkeypatch, _snapshot(), registry_status="draft"
    )
    result = cli._evaluate_registered_input(snapshot_path, 1)
    assert result["look"] == 1
    assert result["result"]["status"] == "scored"


def test_snapshot_hash_mismatch_is_rejected_before_json_parsing(tmp_path, monkeypatch):
    snapshot_path = _registered_cli_fixture(
        tmp_path, monkeypatch, b"not json", registered_snapshot_sha256="0" * 64
    )
    with pytest.raises(ValueError, match="registered snapshot hash mismatch"):
        cli._evaluate_registered_input(snapshot_path, 1)


def test_candidate_outside_registered_half_open_period_is_rejected(
    tmp_path, monkeypatch
):
    snapshot = _snapshot(decision_at="2025-01-01T00:00:00Z")
    snapshot_path = _registered_cli_fixture(tmp_path, monkeypatch, snapshot)
    with pytest.raises(ValueError, match="outside registered test period"):
        cli._evaluate_registered_input(snapshot_path, 1)


@pytest.mark.parametrize("value", ["NaN", "Infinity", "abc"])
def test_non_finite_or_invalid_return_is_reported_as_input_error(
    tmp_path, monkeypatch, capsys, value
):
    snapshot = _snapshot(net_return=value)
    snapshot_path = _registered_cli_fixture(tmp_path, monkeypatch, snapshot)
    assert cli.main(["--input-json", str(snapshot_path), "--look", "1"]) == 2
    output = capsys.readouterr().out
    assert '"mode": "registered_study_read_only"' in output
    assert '"message": "net_return must be a finite decimal string"' in output


def test_insufficient_evidence_uses_exit_code_three(monkeypatch, capsys):
    monkeypatch.setattr(
        cli,
        "_evaluate_registered_input",
        lambda *_: {
            "mode": "registered_study_read_only",
            "result": {"status": "insufficient_evidence"},
        },
    )
    assert cli.main(["--input-json", "snapshot.json", "--look", "1"]) == 3
    assert '"status": "insufficient_evidence"' in capsys.readouterr().out
