import asyncio
import json
import sys
from types import ModuleType, SimpleNamespace

import pytest

from research.upbit_notice_hold import cli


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
