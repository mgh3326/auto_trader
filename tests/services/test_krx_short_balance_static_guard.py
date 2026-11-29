"""The KRX short-balance import reaches no broker, order, approval, MCP, router, task or
scheduler module (hk 7347). Direct imports of every module in the feature are parsed."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[2]
MODULES = (
    REPO / "app/services/krx_short_balance/availability.py",
    REPO / "app/services/krx_short_balance/parser.py",
    REPO / "app/services/krx_short_balance/store.py",
    REPO / "app/services/krx_short_balance/reader.py",
    REPO / "app/models/krx_short_balance.py",
    REPO / "scripts/import_krx_short_balance.py",
)
FORBIDDEN = (
    "app.services.brokers",
    "app.services.order",
    "app.services.execution",
    "app.services.approval",
    "app.services.mandate",
    "app.services.strategy_sleeves",
    "app.services.decision_evidence",
    "app.services.kr_short_credit",
    "app.mcp_server",
    "app.routers",
    "app.tasks",
    "app.flows",
)


def _imports(path: Path) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(), filename=str(path))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


@pytest.mark.parametrize("module", MODULES, ids=lambda p: p.name)
def test_no_forbidden_import(module: Path) -> None:
    offending = sorted(
        name
        for name in _imports(module)
        for prefix in FORBIDDEN
        if name == prefix or name.startswith(prefix + ".")
    )
    assert offending == []


def test_store_is_the_only_module_that_names_the_table_for_writes() -> None:
    writer = REPO / "app/services/krx_short_balance/store.py"
    assert "insert(KrxShortBalanceDaily)" in writer.read_text()
    for module in MODULES:
        if module == writer:
            continue
        assert "on_conflict_do_nothing" not in module.read_text()
