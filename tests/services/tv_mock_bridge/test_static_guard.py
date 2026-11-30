"""hk 7442 boundary guard: the TV alert -> mock order bridge must never reach a
live broker or order module. The bridge may touch only the mock/paper
execution family (mock_strategy recorder/runners, Binance demo and Alpaca
paper adapters). This is a static AST import scan, mirroring
tests/services/test_downside_watch_service_no_broker_imports.py.
"""

from __future__ import annotations

import ast
import pathlib

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]

GUARDED_FILES: tuple[pathlib.Path, ...] = (
    REPO_ROOT / "app" / "services" / "tv_mock_bridge.py",
    REPO_ROOT / "scripts" / "tv_mock_bridge.py",
)

# Any import under app.services.brokers.* must stay inside these demo/paper
# packages. Live broker packages (kis, upbit, kiwoom, toss, nhplug, live
# binance/spot, etc.) and broker order helpers are unreachable by construction.
ALLOWED_BROKER_PREFIXES: tuple[str, ...] = (
    "app.services.brokers.alpaca",
    "app.services.brokers.binance.demo",
    "app.services.brokers.binance.spot_demo",
    "app.services.brokers.binance.futures_demo",
)


def _imported_module_names(tree: ast.Module) -> set[str]:
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
            modules.update(f"{node.module}.{alias.name}" for alias in node.names)
    return modules


@pytest.mark.parametrize("path", GUARDED_FILES, ids=lambda p: p.name)
def test_no_live_broker_imports(path: pathlib.Path) -> None:
    assert path.exists(), f"expected hk 7442 module missing: {path}"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for module in _imported_module_names(tree):
        assert "app.services.kis_trading_service" not in module
        assert not module.startswith("app.mcp_server.tooling"), (
            f"{path.name} imports MCP order/tooling module {module!r}"
        )
        if module.startswith("app.services.brokers."):
            assert any(
                module.startswith(allowed) for allowed in ALLOWED_BROKER_PREFIXES
            ), f"{path.name} imports non-mock broker module {module!r}"
