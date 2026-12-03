"""Static guard for the virtual fill package (hk 7591).

The package is read-only. It imports nothing from the application (no broker,
order, approval, ledger, router, task or scheduler code), and every SQL statement
is a SELECT with no write verb. The fee constant matches the shadow contract.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

PACKAGE = Path(__file__).resolve().parents[3] / "research" / "upbit_virtual_fill"
WRITE_VERBS = re.compile(
    r"\b(INSERT|UPDATE|DELETE|TRUNCATE|ALTER|DROP|CREATE|GRANT|REVOKE|COPY)\b",
    re.IGNORECASE,
)


def _modules() -> list[Path]:
    return sorted(PACKAGE.glob("*.py"))


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module)
    return names


def test_package_imports_no_application_code() -> None:
    for path in _modules():
        offending = sorted(
            name
            for name in _imports(path)
            if name == "app" or name.startswith("app.") or name == "scripts"
        )
        assert offending == [], f"{path.name} imports application code: {offending}"


def test_package_imports_no_broker_or_order_module_even_by_name() -> None:
    forbidden = ("broker", "order", "kis", "upbit_order", "ledger", "approval")
    for path in _modules():
        for name in _imports(path):
            assert not any(token in name for token in forbidden), (path.name, name)


def test_every_sql_statement_is_a_select_without_write_verbs() -> None:
    reader = PACKAGE / "reader.py"
    tree = ast.parse(reader.read_text(encoding="utf-8"))
    statements: list[str] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "text"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and isinstance(node.args[0].value, str)
        ):
            statements.append(node.args[0].value)
    assert statements, "reader.py must define SQL through text()"
    for sql in statements:
        assert re.match(r"\s*(SELECT|WITH)\b", sql, re.IGNORECASE), sql[:60]
        assert not WRITE_VERBS.search(sql), sql[:60]


def test_fee_constant_matches_the_candidate_shadow_contract() -> None:
    from app.services.upbit_intraday_shadow.contracts import FEE_RATE_PER_SIDE
    from research.upbit_virtual_fill import contracts as c

    assert c.FEE_RATE_PER_SIDE == FEE_RATE_PER_SIDE
