"""Static guard: the candidate snapshot reaches no broker, order, approval, ledger,
router, task or scheduler code (hk 7356). Imports are followed transitively."""

from __future__ import annotations

import ast
from collections import deque
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[3]
ENTRY_MODULES = (
    "app.services.upbit_exec_candidates.book",
    "app.services.upbit_exec_candidates.contracts",
    "app.services.upbit_exec_candidates.events",
    "app.services.upbit_exec_candidates.public_book",
    "app.services.upbit_exec_candidates.ranking",
    "app.services.upbit_exec_candidates.reader",
    "app.services.upbit_exec_candidates.service",
    "app.services.upbit_exec_candidates.snapshot",
    "app.services.upbit_exec_candidates.store",
    "app.models.upbit_exec_candidates",
    "app.mcp_server.tooling.upbit_exec_candidates_registration",
    "scripts.upbit_exec_candidates",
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
    "app.services.upbit_wallet_status",
    "app.services.upbit_intraday_shadow",
    "app.services.decision_evidence",
    "app.services.daily_plan",
    "app.mcp_server.tooling.order",
    "app.mcp_server.tooling.orders",
    "app.routers",
    "app.tasks",
    "app.flows",
)
LEAF_PACKAGES = frozenset({"app", "app.models", "app.services", "app.mcp_server"})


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
        if name in LEAF_PACKAGES:
            continue
        path = _module_file(name)
        if path is None:
            continue
        queue.extend(_imports(path) - seen)
    return seen


def test_import_closure_reaches_no_order_surface() -> None:
    reached = _closure()
    assert "app.services.upbit_market_event" in reached
    bad = sorted(
        name
        for name in reached
        if any(name == p or name.startswith(p + ".") for p in FORBIDDEN_PREFIXES)
    )
    assert not bad, f"candidate snapshot reaches a forbidden module: {bad}"


def test_reader_is_select_only_and_store_inserts_only() -> None:
    reader = (REPO / "app/services/upbit_exec_candidates/reader.py").read_text()
    for word in ("INSERT", "UPDATE ", "DELETE", "TRUNCATE"):
        assert word not in reader.upper().replace("UPDATED", "")
    store = (REPO / "app/services/upbit_exec_candidates/store.py").read_text()
    assert "update(" not in store and "delete(" not in store


def test_the_only_http_call_is_the_public_orderbook_get() -> None:
    source = (REPO / "app/services/upbit_exec_candidates/public_book.py").read_text()
    assert "api.upbit.com" in source and "/v1/orderbook" in source
    assert ".post(" not in source and ".delete(" not in source
    assert "Authorization" not in source and "access_key" not in source
