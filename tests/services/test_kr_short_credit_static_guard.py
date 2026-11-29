"""Static guard: the KR short/lending/credit collector reaches no order, ledger,
approval, MCP, router, task, or scheduler module (hk 7288).

The import closure is followed by parsing source. The Toss package is the one
broker boundary: traversal stops there, and the view is the only module allowed to
touch it, exposing three read methods and nothing else.
"""

from __future__ import annotations

import ast
from collections import deque
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[2]
ENTRY_MODULES = (
    "app.services.kr_short_credit.collector",
    "app.services.kr_short_credit.fetch",
    "app.services.kr_short_credit.rows",
    "app.services.kr_short_credit.store",
    "app.services.kr_short_credit.reader",
    "app.services.kr_short_credit.universe",
    "app.services.kr_short_credit.view",
    "app.models.kr_short_credit",
    "scripts.collect_kr_short_credit_daily",
)
# Traversal stops here: the read-only Toss gateway is the single allowed broker import.
BOUNDARY_PREFIXES = ("app.services.brokers.toss",)
FORBIDDEN_PREFIXES = (
    "app.services.brokers.kis",
    "app.services.brokers.kiwoom",
    "app.services.brokers.upbit",
    "app.services.brokers.binance",
    "app.services.brokers.nhplug",
    "app.services.brokers.alpaca",
    "app.services.order",
    "app.services.execution",
    "app.services.approval",
    "app.services.mandate",
    "app.services.strategy_sleeves",
    "app.services.decision_evidence",
    "app.services.order_proposals",
    "app.mcp_server",
    "app.routers",
    "app.tasks",
    "app.flows",
)
LEAF_PACKAGES = frozenset({"app.models", "app.services", "app.core"})
FORBIDDEN_ATTRIBUTES = frozenset(
    {
        "place_order",
        "modify_order",
        "cancel_order",
        "submit_order",
        "stock_program_trades",
        "investor_trading_rankings",
        "stock_investor_trading",
    }
)
PACKAGE = REPO / "app" / "services" / "kr_short_credit"


def _module_file(name: str) -> Path | None:
    parts = name.split(".")
    for candidate in (
        REPO.joinpath(*parts).with_suffix(".py"),
        REPO.joinpath(*parts, "__init__.py"),
    ):
        if candidate.is_file():
            return candidate
    return None


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.add(node.module)
            found.update(f"{node.module}.{alias.name}" for alias in node.names)
    return {name for name in found if name.split(".")[0] in {"app", "scripts"}}


def _closure() -> set[str]:
    seen: set[str] = set()
    queue = deque(ENTRY_MODULES)
    while queue:
        name = queue.popleft()
        if name in seen:
            continue
        seen.add(name)
        if name in LEAF_PACKAGES or name.startswith(BOUNDARY_PREFIXES):
            continue
        path = _module_file(name)
        if path is None:
            continue
        queue.extend(_imports(path))
    return seen


def _forbidden(name: str) -> bool:
    return any(name == p or name.startswith(p + ".") for p in FORBIDDEN_PREFIXES)


def test_collector_reaches_no_order_ledger_approval_or_scheduler_module() -> None:
    reached = _closure()
    assert "app.services.kr_short_credit.collector" in reached
    assert "app.services.kr_short_credit.view" in reached
    assert sorted(name for name in reached if _forbidden(name)) == []


def test_only_the_view_module_imports_the_toss_client() -> None:
    for path in PACKAGE.glob("*.py"):
        imports = _imports(path)
        toss = sorted(n for n in imports if n.startswith("app.services.brokers.toss"))
        if path.name == "view.py":
            allowed = (
                "app.services.brokers.toss.client",
                "app.services.brokers.toss.dto",
            )
            assert toss and all(n.startswith(allowed) for n in toss)
        else:
            # the DTO is pure parsing (typing and strict decoding); only the client is a gateway
            assert all(n.startswith("app.services.brokers.toss.dto") for n in toss), (
                path.name
            )
            assert not any("brokers.toss.client" in n for n in imports), path.name


def test_view_exposes_only_three_read_methods() -> None:
    from app.services.kr_short_credit.view import KrShortCreditReadView

    public = {name for name in vars(KrShortCreditReadView) if not name.startswith("_")}
    assert public == {"short_selling", "securities_lending", "credit_trades", "aclose"}
    for forbidden in FORBIDDEN_ATTRIBUTES:
        assert not hasattr(KrShortCreditReadView, forbidden)


def test_package_never_names_an_order_or_ledger_table() -> None:
    text = "\n".join(p.read_text(encoding="utf-8") for p in PACKAGE.glob("*.py"))
    for forbidden in (
        "order_ledger",
        "order_proposals",
        "execution_ledger",
        "kis_live",
        "order_send_intents",
        "place_order",
    ):
        assert forbidden not in text, forbidden
