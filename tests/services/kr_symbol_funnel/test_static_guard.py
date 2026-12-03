"""Static guard: the KR symbol funnel only SELECTs and reaches no order surface (hk 8013).

Imports are followed transitively (function-level imports included).
"""

from __future__ import annotations

import ast
import re
from collections import deque
from pathlib import Path

import pytest

from app.services.kr_symbol_funnel import reader

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[3]
ENTRY_MODULES = (
    "app.services.kr_symbol_funnel.reader",
    "app.services.kr_symbol_funnel.render",
    "app.services.kr_symbol_funnel.rules",
    "app.services.kr_symbol_funnel.service",
    "app.services.kr_symbol_funnel.vocabulary",
    "app.mcp_server.tooling.kr_symbol_funnel_registration",
    "scripts.kr_symbol_funnel",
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
    "app.services.nhplug",
    "app.services.upbit_krw_strategy",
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
    assert "app.services.level_plans.outcomes" in reached
    bad = sorted(
        name
        for name in reached
        if any(name == p or name.startswith(p + ".") for p in FORBIDDEN_PREFIXES)
    )
    assert not bad, f"the funnel reaches a forbidden module: {bad}"


def test_every_statement_is_one_select_and_pinned() -> None:
    reader.assert_read_only(reader.QUERIES)
    for name, sql in reader.QUERIES.items():
        assert sql.lstrip().split(None, 1)[0].lower() in {"select", "with"}, name
        assert ";" not in sql, name
    assert set(reader._EXPANDING) <= set(reader.QUERIES)


@pytest.mark.parametrize(
    "sql",
    [
        "INSERT INTO t VALUES (1)",
        "SELECT 1; DELETE FROM t",
        "WITH x AS (UPDATE t SET a = 1 RETURNING 1) SELECT * FROM x",
        "SELECT 1 FROM t FOR UPDATE",
    ],
)
def test_the_guard_rejects_writes(sql) -> None:
    with pytest.raises(ValueError):
        reader.assert_read_only({"bad": sql})


def test_the_funnel_never_commits_flushes_or_adds() -> None:
    forbidden = re.compile(r"\.(commit|flush|add|add_all|merge|delete)\(")
    for path in (
        *(REPO / "app/services/kr_symbol_funnel").glob("*.py"),
        REPO / "scripts/kr_symbol_funnel.py",
        REPO / "app/mcp_server/tooling/kr_symbol_funnel_registration.py",
    ):
        assert not forbidden.search(path.read_text()), path.name


def test_trace_reads_inside_one_read_only_snapshot() -> None:
    source = (REPO / "app/services/kr_symbol_funnel/service.py").read_text()
    assert "read_snapshot" in source
    snapshot = (REPO / "app/services/retro_v1/envelope.py").read_text()
    assert "REPEATABLE READ READ ONLY" in snapshot


def test_kiwoom_order_query_excludes_cancel_ack_children() -> None:
    from contextlib import closing
    from sqlite3 import connect

    clause = (
        next(
            part
            for part in reader.QUERIES["orders"].split("UNION ALL")
            if "FROM review.kiwoom_mock_order_ledger" in part
        )
        .replace("review.", "")
        .replace("id::text", "CAST(id AS TEXT)")
        .replace("IN :symbols", "IN (:symbol)")
    )
    with closing(connect(":memory:")) as db:
        db.execute(
            "CREATE TABLE kiwoom_mock_order_ledger (id, symbol, side, lifecycle_state,"
            " filled_qty, quantity, created_at, market, operation_kind)"
        )
        db.executemany(
            "INSERT INTO kiwoom_mock_order_ledger VALUES (?, '000660', 'buy',"
            " 'accepted', 0, 1, '2026-12-03', 'kr', ?)",
            [(1, "place"), (2, "cancel")],
        )
        rows = db.execute(
            clause,
            {
                "symbol": "000660",
                "start_at": "2026-12-03",
                "end_at": "2026-12-04",
            },
        ).fetchall()
    assert [row[1] for row in rows] == ["1"]
