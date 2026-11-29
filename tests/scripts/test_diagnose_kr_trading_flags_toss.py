"""hk 7348 — the Toss difference CLI is SELECT-only, sanitized and fails visibly."""

import ast
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from scripts import diagnose_kr_trading_flags_toss as cli

pytestmark = pytest.mark.unit

SCRIPT = Path(cli.__file__)
HEADER = (
    "code,name,market,group,nxtSupported,tradingSuspended,krxTradingSuspended,"
    "nxtTradingSuspended,commonShare,spac,clearance,riskLevel,listDate,nxtOpenDate\n"
)
ROW = "005930,n,코스피,주권,False,True,False,False,True,False,False,1,,\n"


def _csv(tmp_path: Path, name: str, body: str) -> Path:
    path = tmp_path / name
    path.write_text(HEADER + body, encoding="utf-8")
    return path


def test_script_is_select_only_and_imports_no_order_path() -> None:
    source = SCRIPT.read_text(encoding="utf-8")
    upper = source.upper()
    for verb in ("INSERT ", "UPDATE ", "DELETE ", "TRUNCATE ", "ALTER ", "CREATE "):
        assert verb not in upper, verb
    assert "postgresql_readonly=True" in source
    assert "'8000'" in source
    tree = ast.parse(source)
    modules = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            modules.append(node.module)
        elif isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
    for module in modules:
        for forbidden in ("brokers", "order", "ledger", "approval", "mcp_server"):
            assert forbidden not in module, module


@pytest.mark.asyncio
async def test_report_is_printed_and_engine_disposed(monkeypatch, tmp_path, capsys):
    snapshot = _csv(tmp_path, "toss.csv", ROW)
    candidates = _csv(tmp_path, "cand.csv", "")
    engine = MagicMock()
    engine.dispose = AsyncMock()
    monkeypatch.setattr(cli, "engine", engine)
    monkeypatch.setattr(cli, "load_database_state", AsyncMock(return_value=({}, [])))
    assert await cli.run(snapshot, candidates, 5) == 0
    report = json.loads(capsys.readouterr().out)
    halt = report["stored_flag_agreement"]["categories"]["trading_halt"]
    assert halt["counts"]["unknown_no_stored_row"] == 1
    assert report["krx_after_list"]["state"] == "not_imported"
    assert report["snapshot"]["file"] == "toss.csv"
    assert report["first_n"] == 5
    engine.dispose.assert_awaited_once()


@pytest.mark.asyncio
async def test_database_failure_is_nonzero_and_sanitized(monkeypatch, tmp_path, capsys):
    snapshot = _csv(tmp_path, "toss.csv", ROW)
    candidates = _csv(tmp_path, "cand.csv", "")
    engine = MagicMock()
    engine.dispose = AsyncMock()
    monkeypatch.setattr(cli, "engine", engine)
    monkeypatch.setattr(
        cli,
        "load_database_state",
        AsyncMock(side_effect=RuntimeError("postgresql://private-dsn")),
    )
    assert await cli.run(snapshot, candidates, 5) == 1
    output = capsys.readouterr().out
    assert '"status": "unavailable"' in output
    assert '"error_class": "RuntimeError"' in output
    assert "private-dsn" not in output
    engine.dispose.assert_awaited_once()


@pytest.mark.asyncio
async def test_invalid_snapshot_fails_before_any_database_access(
    monkeypatch, tmp_path, capsys
):
    bad = tmp_path / "bad.csv"
    bad.write_text("code,name\n005930,x\n", encoding="utf-8")
    candidates = _csv(tmp_path, "cand.csv", "")
    loader = AsyncMock()
    engine = MagicMock()
    engine.dispose = AsyncMock()
    monkeypatch.setattr(cli, "engine", engine)
    monkeypatch.setattr(cli, "load_database_state", loader)
    assert await cli.run(bad, candidates, 5) == 1
    assert '"status": "invalid_input"' in capsys.readouterr().out
    loader.assert_not_awaited()


def test_first_n_is_bounded() -> None:
    assert cli.parse_args(["--snapshot", "a", "--candidates", "b"]).first_n == 20
    assert (
        cli.parse_args(
            ["--snapshot", "a", "--candidates", "b", "--first-n", "500"]
        ).first_n
        == 500
    )
    for bad in ("0", "501", "x"):
        with pytest.raises(SystemExit):
            cli.parse_args(["--snapshot", "a", "--candidates", "b", "--first-n", bad])
