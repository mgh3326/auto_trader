"""The USD-M quote shadow has no order, signed client, or ledger surface."""

import ast
from pathlib import Path

REPO = Path(__file__).resolve().parents[5]
PKG = REPO / "app/services/brokers/binance/usdm_quote_shadow"
CLI = REPO / "scripts/binance_usdm_quote_compare.py"
FORBIDDEN_IMPORTS = (
    "execution_client",
    "futures_demo",
    "spot_demo",
    "ledger",
    "order",
    "execution",
    "transport",
    "rest_client",
    "app.models",
    "sqlalchemy",
    "taskiq",
)
FORBIDDEN_NAMES = {
    "submit_order",
    "cancel_order",
    "place_order",
    "new_order",
    "record_fill",
}


def _imports(path: Path) -> list[str]:
    tree = ast.parse(path.read_text())
    imports = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imports.extend(item.name for item in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.append(node.module)
    return imports


def _files() -> list[Path]:
    return [*PKG.glob("*.py"), CLI]


def test_no_order_signed_rest_or_ledger_imports() -> None:
    offenders = [
        (path.name, module)
        for path in _files()
        for module in _imports(path)
        if any(fragment in module for fragment in FORBIDDEN_IMPORTS)
    ]
    assert not offenders, offenders


def test_no_order_capability_names() -> None:
    for path in _files():
        tree = ast.parse(path.read_text())
        names = (
            {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
            | {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
            | {
                node.name
                for node in ast.walk(tree)
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
        )
        assert not (names & FORBIDDEN_NAMES), (path.name, names & FORBIDDEN_NAMES)


def test_gate_is_default_off_and_no_scheduler_imports() -> None:
    source = (PKG / "collector.py").read_text()
    assert 'environ.get(ENABLE_ENV) != "true"' in source
    assert "taskiq" not in source.lower() and "cron" not in source.lower()
    assert "httpx.AsyncClient" in source and "follow_redirects=False" in source
    assert "proxy=None" in source
