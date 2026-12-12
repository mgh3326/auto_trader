"""hk 7464 — the level-plan package cannot reach an order path.

Static only: parse every module of ``app/services/level_plans`` and the router,
including imports written inside functions, and refuse a reference to a broker
account/order surface, an order proposal path, the execution ledger, a sleeve or
the order gateway. The Binance exceptions are public demo market data and the
ledger service inventory reader in readers.py, and ``store`` may only write the two level-plan tables.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[3]
PACKAGE = ROOT / "app" / "services" / "level_plans"
ROUTER = ROOT / "app" / "routers" / "level_plans.py"

DENIED_PREFIXES = (
    "app.services.execution_intent_gateway",
    "app.services.order_proposals",
    "app.services.execution_ledger",
    "app.services.strategy_sleeves",
    "app.services.mechanical_loss_cut.live",
    "app.services.brokers.kis",
    "app.services.brokers.toss",
    "app.services.brokers.upbit",
    "app.services.brokers.kiwoom",
    "app.services.brokers.alpaca",
    "app.services.brokers.nhplug",
)
#: The one broker module allowed, and only for public market data.
ALLOWED_BROKER_IMPORT = "app.services.brokers.binance.public_daily"
DENIED_TOKENS = (
    "submit_order",
    "place_order",
    "cancel_order",
    "modify_order",
    "execution_ledger",
    "order_proposals",
)


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text())
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


def _sources() -> list[Path]:
    return sorted(PACKAGE.glob("*.py")) + [ROUTER]


@pytest.mark.parametrize("path", _sources(), ids=lambda item: item.name)
def test_no_order_or_ledger_import(path: Path) -> None:
    for name in _imports(path):
        if (
            path == PACKAGE / "readers.py"
            and name == "app.services.brokers.binance.demo.ledger"
        ):
            continue
        for denied in DENIED_PREFIXES:
            assert not name.startswith(denied), f"{path.name} imports {name}"
        if name.startswith("app.services.brokers") and name not in {
            ALLOWED_BROKER_IMPORT,
            "app.services.brokers",
        }:
            raise AssertionError(f"{path.name} imports {name}")
        if name == "app.services.brokers":
            raise AssertionError(f"{path.name} imports the whole broker package")


@pytest.mark.parametrize("path", _sources(), ids=lambda item: item.name)
def test_no_order_tokens(path: Path) -> None:
    text = path.read_text()
    for token in DENIED_TOKENS:
        assert token not in text, f"{path.name} mentions {token}"


def _without_docstring(path: Path) -> str:
    tree = ast.parse(path.read_text())
    doc = ast.get_docstring(tree)
    text = path.read_text()
    return text.replace(doc, "") if doc else text


def test_store_writes_only_the_level_plan_tables() -> None:
    text = _without_docstring(PACKAGE / "store.py")
    assert "INSERT INTO public.level_plan_batches" in text
    assert "INSERT INTO public.level_plans" in text
    for forbidden in ("UPDATE ", "DELETE ", "TRUNCATE"):
        assert forbidden not in text
    # The only other statement writes are the advisory lock and the version read.
    assert "pg_advisory_xact_lock" in text
    assert text.count("INSERT INTO") == 2


def test_the_binance_import_is_the_public_reader_only() -> None:
    producer = (PACKAGE / "producer.py").read_text()
    assert "from app.services.brokers.binance.public_daily import" in producer
    assert "market_data" not in producer
