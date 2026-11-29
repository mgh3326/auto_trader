"""Static guard: the KRX short-selling collector reaches no order, broker, ledger,
approval, MCP, router, task, or the member-login KRX scraper (hk 7302).

Imports are followed transitively by parsing source, so an indirect path fails here.
"""

from __future__ import annotations

import ast
from collections import deque
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[3]
ENTRY_MODULES = (
    "app.services.krx_short_daily.client",
    "app.services.krx_short_daily.collector",
    "app.services.krx_short_daily.errors",
    "app.services.krx_short_daily.parse",
    "app.services.krx_short_daily.spec",
    "app.services.krx_short_daily.store",
    "app.models.krx_short_daily",
    "scripts.collect_krx_short_daily",
)
FORBIDDEN_PREFIXES = (
    "app.services.brokers",
    "app.services.order",
    "app.services.execution",
    "app.services.approval",
    "app.services.mandate",
    "app.services.strategy_sleeves",
    "app.services.kis",
    "app.services.kiwoom",
    "app.services.toss",
    "app.services.upbit",
    "app.services.binance",
    "app.services.nhplug",
    "app.services.decision_evidence",
    "app.services.kr_symbol_universe_service",
    "app.mcp_server",
    "app.routers",
    "app.tasks",
    "app.flows",
    "app.services.krx_after_market",
    "app.services.krx_symbol_universe",
    "app.services.krx_official_daily",
)
# The member-login scraper that needs a KRX account; this collector must not reach it.
FORBIDDEN_EXACT = frozenset({"app.services.krx"})
LEAF_PACKAGES = frozenset({"app.models", "app.services"})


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
    queue: deque[str] = deque(ENTRY_MODULES)
    while queue:
        name = queue.popleft()
        if name in seen:
            continue
        seen.add(name)
        path = _module_file(name)
        if path is None:
            continue
        for dependency in _imports(path):
            if dependency in LEAF_PACKAGES:
                continue
            queue.append(dependency)
    return seen


def test_every_entry_module_exists() -> None:
    for name in ENTRY_MODULES:
        assert _module_file(name) is not None, name


def test_closure_reaches_no_order_broker_ledger_approval_or_login_scraper() -> None:
    offenders = sorted(
        name
        for name in _closure()
        if name in FORBIDDEN_EXACT or name.startswith(FORBIDDEN_PREFIXES)
    )
    assert offenders == []


def test_the_package_reads_no_credential_and_names_no_auth_key() -> None:
    package = REPO / "app" / "services" / "krx_short_daily"
    for path in package.glob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "os.environ" not in text, path.name
        assert "AUTH_KEY" not in text, path.name
        assert "KRX_OPENAPI" not in text, path.name
