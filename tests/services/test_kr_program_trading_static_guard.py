"""Static boundary for the KR program-trading collector (hk 8035): read-only, credential-free."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[2]
SOURCES = sorted(
    [
        *(ROOT / "app" / "services" / "kr_program_trading").glob("*.py"),
        ROOT / "scripts" / "collect_kr_program_trading.py",
    ]
)
FORBIDDEN_FRAGMENTS = (
    "brokers",
    "order",
    "approval",
    "mcp_server",
    "routers",
    "tasks",
    "taskiq",
    "ledger",
    "scheduler",
    "sleeve",
    "mandate",
    "core.config",
    "core.settings",
)


def _imports(path: Path) -> set[str]:
    modules: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.ImportFrom):
            modules.add(node.module or "")
        elif isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
    return modules


def test_sources_are_discovered() -> None:
    assert len(SOURCES) >= 6


@pytest.mark.parametrize("path", SOURCES, ids=lambda p: p.name)
def test_no_order_broker_ledger_or_credential_import(path: Path) -> None:
    for module in _imports(path):
        for fragment in FORBIDDEN_FRAGMENTS:
            assert fragment not in module, f"{path.name} imports {module}"


def test_client_never_reads_the_environment_or_follows_redirects() -> None:
    source = (
        ROOT / "app" / "services" / "kr_program_trading" / "client.py"
    ).read_text()
    assert "os.environ" not in source
    assert "follow_redirects=False" in source
    assert 'ALLOWED_HOST = "stock.naver.com"' in source
