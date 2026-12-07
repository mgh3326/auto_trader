"""hk 8543 acceptance 2 — the draft box imports no order, broker or ledger path.

Walks local AST imports starting at the draft package, router and MCP tool.
"""

from __future__ import annotations

import ast
from importlib.util import resolve_name
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[3]
PACKAGE = ROOT / "app/services/order_drafts"
ROUTER = ROOT / "app/routers/order_drafts.py"
REGISTRATION = ROOT / "app/mcp_server/tooling/order_drafts_registration.py"

FORBIDDEN = (
    "app.services.brokers",
    "app.services.orders",
    "app.services.order_proposals",
    "app.services.order_requests",
    "app.services.nhplug_mock",
    "app.services.kis_futures_mock",
    "app.services.mock_strategy",
    "app.services.execution_intent_gateway",
    "app.services.execution_ledger",
    "app.services.execution_child_requests",
    "app.services.strategy_sleeves",
    "app.services.fillwire",
    "app.services.fill_intent",
    "app.services.order_send_intent_service",
    "app.services.kis_trading_service",
    "app.services.kis_live_order_ledger_service",
    "app.services.kiwoom_mock_order_ledger_service",
    "app.services.toss_live_order_ledger_service",
    "app.services.alpaca_paper_ledger_service",
    "app.models.order_proposals",
    "app.models.execution_intent",
    "app.models.execution_ledger",
    "app.tasks",
)

FORBIDDEN_TABLE_TEXT = (
    "order_proposals",
    "order_send_intents",
    "execution_intents",
    "execution_child_requests",
    "execution_ledger",
    "order_requests",
    "kis_mock_order_ledger",
    "kiwoom_mock_order_ledger",
    "alpaca_paper_order_ledger",
    "mock_strategy_orders",
    "fillwire",
)


def _imports(path: Path) -> set[str]:
    package = ".".join(path.parent.relative_to(ROOT).parts)
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.ImportFrom):
            module = resolve_name("." * node.level + (node.module or ""), package)
            names.add(module)
            for alias in node.names:
                submodule = f"{module}.{alias.name}"
                if _module_path(submodule) is not None:
                    names.add(submodule)
        elif isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
    return names


def _forbidden(name: str) -> bool:
    # The level-plan package initializer is inert and vocabulary is pure.
    if name == "app.services.level_plans.vocabulary":
        return False
    return (
        name.startswith(FORBIDDEN)
        or name.startswith("app.services.level_plans.")
        or name.startswith("app.")
        and any(word in name for word in ("ledger", "dispatch", "reservation"))
    )


def _module_path(name: str) -> Path | None:
    base = ROOT / name.replace(".", "/")
    if base.with_suffix(".py").is_file():
        return base.with_suffix(".py")
    if (base / "__init__.py").is_file():
        return base / "__init__.py"
    return None


def test_draft_import_closure_reaches_no_broker_or_order_module() -> None:
    seen: set[str] = set()
    pending = [
        ".".join(path.relative_to(ROOT).with_suffix("").parts).removesuffix(".__init__")
        for path in (*PACKAGE.rglob("*.py"), ROUTER, REGISTRATION)
    ]
    offenders: list[str] = []
    while pending:
        name = pending.pop()
        if name in seen:
            continue
        seen.add(name)
        path = _module_path(name)
        if path is None:
            continue
        dependencies = _imports(path)
        # Importing a module also loads its parent package initializers.
        parts = name.split(".")
        dependencies.update(".".join(parts[:i]) for i in range(1, len(parts)))
        for imported in sorted(dependencies):
            if _forbidden(imported):
                offenders.append(f"{name} -> {imported}")
            else:
                pending.append(imported)
    assert offenders == []
    # the closure really walked into the pure vocabularies it reuses
    assert "app.services.daily_plan.vocabulary" in seen
    assert "app.services.level_plans.vocabulary" in seen


def test_no_module_writes_or_reads_an_order_ledger_table() -> None:
    for path in (*PACKAGE.glob("*.py"), ROUTER, REGISTRATION):
        text = path.read_text()
        for table in FORBIDDEN_TABLE_TEXT:
            assert table not in text, f"{path.name} names {table}"
