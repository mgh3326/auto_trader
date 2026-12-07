"""hk 8543 acceptance 2 — the draft box imports no order, broker or ledger path.

Direct imports are scanned with ``ast`` and the ``app.services`` import closure is
walked statically. The router and the MCP registration module are scanned too.
No database.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[3]
PACKAGE = ROOT / "app/services/order_drafts"
ROUTER = ROOT / "app/routers/order_drafts.py"
REGISTRATION = ROOT / "app/mcp_server/tooling/order_drafts_registration.py"

FORBIDDEN = (
    "app.services.brokers",
    "app.services.order_proposals",
    "app.services.order_requests",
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

# ``level_plans.vocabulary`` is a pure closed-vocabulary module; its producer,
# service and store are order-plan writers.
FORBIDDEN_EXACT = (
    "app.services.level_plans",
    "app.services.level_plans.producer",
    "app.services.level_plans.service",
    "app.services.level_plans.store",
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


def _imports(path: Path) -> list[str]:
    names: list[str] = []
    for node in ast.walk(ast.parse(path.read_text())):
        if isinstance(node, ast.ImportFrom) and node.module:
            names.append(node.module)
        elif isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
    return names


def _forbidden(name: str) -> bool:
    if name in FORBIDDEN_EXACT:
        return True
    if name == "app.services.level_plans.vocabulary":
        return False
    return name.startswith(FORBIDDEN) or name.startswith("app.services.level_plans.")


@pytest.mark.parametrize("path", sorted(PACKAGE.glob("*.py")), ids=lambda p: p.name)
def test_no_package_module_imports_an_order_or_broker_path(path: Path) -> None:
    assert [n for n in _imports(path) if _forbidden(n)] == []


@pytest.mark.parametrize("path", [ROUTER, REGISTRATION], ids=lambda p: p.name)
def test_the_router_and_tools_import_no_order_or_broker_path(path: Path) -> None:
    assert [n for n in _imports(path) if _forbidden(n)] == []


def _module_path(name: str) -> Path | None:
    base = ROOT / name.replace(".", "/")
    if base.with_suffix(".py").is_file():
        return base.with_suffix(".py")
    if (base / "__init__.py").is_file():
        return base / "__init__.py"
    return None


def test_the_service_import_closure_reaches_no_broker_or_order_module() -> None:
    seen: set[str] = set()
    pending = [
        f"app.services.order_drafts.{p.stem}"
        for p in PACKAGE.glob("*.py")
        if p.stem != "__init__"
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
        for imported in _imports(path):
            if _forbidden(imported):
                offenders.append(f"{name} -> {imported}")
            elif imported.startswith("app.services."):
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
