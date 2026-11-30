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

# Pin repository dependencies at their explicit import sites. An import of
# a parent package is not equivalent to an import of an allowed adapter.
ALLOWED_IMPORTS = {
    "app.core.db": {"AsyncSessionLocal"},
    "app.models.tradingview_alert": {"TradingViewAlert"},
    "app.services.brokers.alpaca.exceptions": {"AlpacaPaperOrderNotFound"},
    "app.services.brokers.binance.demo.errors": {"BinanceDemoOrderNotFound"},
    "app.services.brokers.yahoo.client": {"fetch_fast_info"},
    "app.services.mock_strategy": {"us_broker"},
    "app.services.mock_strategy.crypto_brokers": {"build_broker"},
    "app.services.mock_strategy.crypto_orders": {"positive"},
    "app.services.mock_strategy.us": {"UsPaperStrategy", "order_request"},
    "app.services.mock_strategy.crypto_runner": {"_send", "_save"},
    "app.services.mock_strategy.recorder": {"MockStrategyRecorder", "OrderIntent"},
    "app.services.tv_mock_bridge": {
        "client_order_id",
        "load_registry",
        "plan_for_alert",
        "reconcile_signal",
        "require_bridge_enabled",
        "run_signal",
    },
}


def _repository_imports(tree: ast.Module):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in {"app", "scripts", "research"}:
                    yield alias.name, set()
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level or module.split(".")[0] in {"app", "scripts", "research"}:
                yield module, {alias.name for alias in node.names}


@pytest.mark.parametrize("path", GUARDED_FILES, ids=lambda p: p.name)
def test_no_live_broker_imports(path: pathlib.Path) -> None:
    assert path.exists(), f"expected hk 7442 module missing: {path}"
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    for module, names in _repository_imports(tree):
        assert names and names <= ALLOWED_IMPORTS.get(module, set()), (
            f"{path.name} imports unapproved dependency {module!r}: {sorted(names)}"
        )
