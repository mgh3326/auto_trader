"""CLI surface for the KR program-trading collector (hk 8035); no network, no database."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from scripts import collect_kr_program_trading as cli

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[2]


def test_dry_run_is_the_default_and_commit_is_explicit() -> None:
    args = cli.parse_args(["--bizdate", "2026-12-01"])
    assert args.dry_run is True
    assert args.bizdate_value.isoformat() == "2026-12-01"
    assert args.market == ("KOSDAQ", "KOSPI")
    assert args.venue == ("KRX", "NXT")
    assert args.period == ("DATE", "TIME")
    assert cli.parse_args(["--bizdate", "2026-12-01", "--commit"]).dry_run is False


def test_csv_selectors_accept_subsets_and_reject_unknown_values() -> None:
    args = cli.parse_args(
        ["--bizdate", "2026-12-01", "--market", "kospi", "--period", "time"]
    )
    assert args.market == ("KOSPI",)
    assert args.period == ("TIME",)
    with pytest.raises(SystemExit):
        cli.parse_args(["--bizdate", "2026-12-01", "--market", "KONEX"])
    with pytest.raises(SystemExit):
        cli.parse_args(["--bizdate", "2026-12-01", "--period", "HOUR"])


def test_max_pages_is_bounded() -> None:
    with pytest.raises(SystemExit):
        cli.parse_args(["--bizdate", "2026-12-01", "--max-pages", "0"])
    with pytest.raises(SystemExit):
        cli.parse_args(["--bizdate", "2026-12-01", "--max-pages", "201"])


def test_database_modules_are_imported_only_inside_the_commit_branch() -> None:
    tree = ast.parse((ROOT / "scripts" / "collect_kr_program_trading.py").read_text())
    top_level_modules: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            top_level_modules.add(node.module or "")
        elif isinstance(node, ast.Import):
            top_level_modules.update(alias.name for alias in node.names)
    assert "app.core.db" not in top_level_modules
    assert not any(module.endswith(".store") for module in top_level_modules)
