"""Migration shape (offline render, no database) and the module's safety boundary."""

from __future__ import annotations

import ast
import importlib.util
import io
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.models.base import Base
from app.models.execution_intent import ExecutionChildRequest, ExecutionIntent
from app.schemas.execution_intent import (
    MAX_INTENT_NOTIONAL_KRW,
    MAX_INTENT_QUANTITY,
    MAX_LIMIT_PRICE_KRW,
    MAX_SLIPPAGE_BPS,
    MAX_STRATEGY_LENGTH,
)
from app.services.execution_intent_gateway.store import MAX_INTENT_LIFETIME

ROOT = Path(__file__).resolve().parents[3]
MIGRATION = ROOT / "alembic/versions/20261101_rob1440_intent_gateway.py"
#: hk 5441 extends both tables; the model is the two revisions together.
HK5441_MIGRATION = ROOT / "alembic/versions/20261120_hk5441_upbit_intent_gateway.py"
PACKAGE = ROOT / "app/services/execution_intent_gateway"


def _load_migration() -> Any:
    spec = importlib.util.spec_from_file_location("rob1440_migration", MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _load_hk5441() -> Any:
    spec = importlib.util.spec_from_file_location("hk5441_migration", HK5441_MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _hk5441_alters(table: str) -> str:
    """What hk 5441 adds to or replaces on one table, as SQL text."""
    return "\n".join(
        statement
        for statement in _load_hk5441().ALTER_DDL
        if f"review.{table} " in statement
    )


def _hk6991_alters(table: str) -> str:
    """What hk 6991 adds to or replaces on one table (the v3 plan binding)."""
    path = MIGRATION.with_name("20261127_hk6991_intent_v3.py")
    spec = importlib.util.spec_from_file_location("hk6991_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return "\n".join(
        statement for statement in module.ALTER_DDL if f"review.{table} " in statement
    )


def _hk8004_alters(table: str) -> str:
    """What hk 8004 adds to or replaces on one table (the level plan binding)."""
    path = MIGRATION.with_name("20261202_hk8004_level_intent.py")
    spec = importlib.util.spec_from_file_location("hk8004_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return "\n".join(
        statement for statement in module.ALTER_DDL if f"review.{table} " in statement
    )


def _hk8063_alters(table: str) -> str:
    """What hk 8063 adds to or replaces on one table (the level plan reduce binding)."""
    path = MIGRATION.with_name("20261202_hk8063_level_reduce_intent.py")
    spec = importlib.util.spec_from_file_location("hk8063_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return "\n".join(
        statement for statement in module.ALTER_DDL if f"review.{table} " in statement
    )


def _hk8219_alters(table: str) -> str:
    """What hk 8219 changes for live KIS level-plan bindings."""
    path = MIGRATION.with_name("20261203_hk8219_kis_live_intent.py")
    spec = importlib.util.spec_from_file_location("hk8219_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return "\n".join(
        statement for statement in module.ALTER_DDL if f"review.{table} " in statement
    )


def _hk8354_alters(table: str) -> str:
    """What hk 8354 changes for Toss live level-plan bindings."""
    path = MIGRATION.with_name("20261204_hk8354_toss_live_intent.py")
    spec = importlib.util.spec_from_file_location("hk8354_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return "\n".join(
        statement for statement in module.ALTER_DDL if f"review.{table} " in statement
    )


def _hk8500_alters(table: str) -> str:
    """What hk 8500 changes for Upbit live level-plan bindings."""
    path = MIGRATION.with_name("20261205_hk8500_upbit_level_intent.py")
    spec = importlib.util.spec_from_file_location("hk8500_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return "\n".join(
        statement for statement in module.ALTER_DDL if f"review.{table} " in statement
    )


def _hk8795_alters(table: str) -> str:
    if table != "execution_intents":
        return ""
    path = MIGRATION.with_name("20261212_hk8795_alpaca_intent.py")
    spec = importlib.util.spec_from_file_location("hk8795_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.INTENT_ACCOUNT_BY_VERSION_SQL + module.INTENT_V3_WITH_ALPACA_SQL


def _hk8793_alters(table: str) -> str:
    """What hk 8793 changes for the Binance Spot Demo level-plan binding."""
    path = MIGRATION.with_name("20261212_hk8793_binance_demo_intent.py")
    spec = importlib.util.spec_from_file_location("hk8793_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return "\n".join(
        statement for statement in module.ALTER_DDL if f"review.{table} " in statement
    )


def _render_upgrade() -> str:
    module = _load_migration()
    buffer = io.StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql",
        # Alembic applies this naming convention at upgrade time, as env.py does.
        opts={
            "as_sql": True,
            "output_buffer": buffer,
            "target_metadata": Base.metadata,
        },
    )
    with Operations.context(context):
        module.upgrade()
    return buffer.getvalue()


def _render_downgrade() -> str:
    module = _load_migration()
    buffer = io.StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql",
        opts={"as_sql": True, "output_buffer": buffer},
    )
    with Operations.context(context):
        module.downgrade()
    return buffer.getvalue()


def _table_block(sql: str, table: str) -> str:
    start = sql.index(f"CREATE TABLE review.{table} (")
    return sql[start : sql.index(";", start)]


def test_migration_is_additive_and_grants_no_delete() -> None:
    sql = _render_upgrade()
    assert "ALTER TABLE" not in sql.upper()
    assert "DROP TABLE" not in sql.upper()
    assert "DROP COLUMN" not in sql.upper()
    assert "GRANT SELECT, INSERT ON review.execution_intents" in sql
    grants = sql.split("DO $$", 1)[1]
    assert "DELETE" not in grants
    assert "GRANT SELECT, INSERT ON review.execution_child_requests" in grants
    # SELECT ... FOR UPDATE on the intent row needs UPDATE on one column.
    assert "GRANT UPDATE (id) ON review.execution_intents" in grants
    assert (
        "GRANT UPDATE (state, broker_order_id, result, finished_at) "
        "ON review.execution_child_requests" in grants
    )


def test_journal_guard_covers_every_column_except_the_outcome_columns() -> None:
    # hk 5441 replaced the guard; the journal runs the latest one.
    guard = next(
        statement
        for statement in _load_hk5441().GUARD_DDL
        if "execution_child_requests_guard()" in statement
        and "CREATE OR REPLACE" in statement
    )
    outcome_columns = {"state", "broker_order_id", "result", "finished_at"}
    for column in ExecutionChildRequest.__table__.columns:
        compared = f"NEW.{column.name} IS DISTINCT FROM OLD.{column.name}" in guard
        assert compared is (column.name not in outcome_columns), column.name


def test_guards_cover_every_row_write_on_both_tables() -> None:
    sql = _render_upgrade()
    for table, trigger in (
        ("execution_intents", "trg_execution_intents_guard"),
        ("execution_child_requests", "trg_execution_child_requests_guard"),
    ):
        assert f"CREATE TRIGGER {trigger}" in sql
        assert f"BEFORE INSERT OR UPDATE OR DELETE ON review.{table}" in sql


def test_downgrade_checks_for_rows_before_it_drops_anything() -> None:
    sql = _render_downgrade()
    assert "LOCK TABLE review.execution_child_requests" in sql
    assert sql.index("RAISE EXCEPTION") < sql.index("DROP INDEX")
    assert sql.index("RAISE EXCEPTION") < sql.index("DROP TABLE")


def test_intent_checks_repeat_the_schema_caps() -> None:
    block = _table_block(_render_upgrade(), "execution_intents")
    assert f"max_quantity BETWEEN 1 AND {MAX_INTENT_QUANTITY}" in block
    assert f"max_notional_krw BETWEEN 1 AND {MAX_INTENT_NOTIONAL_KRW}" in block
    assert f"limit_price_krw BETWEEN 1 AND {MAX_LIMIT_PRICE_KRW}" in block
    assert f"max_slippage_bps BETWEEN 0 AND {MAX_SLIPPAGE_BPS}" in block
    assert f"char_length(strategy) BETWEEN 1 AND {MAX_STRATEGY_LENGTH}" in block


def test_intent_expiry_guard_matches_the_store_window() -> None:
    assert MAX_INTENT_LIFETIME == timedelta(hours=24)
    assert "now() + interval '24 hours'" in _render_upgrade()


def test_the_toss_branch_repeats_the_stage_one_bound() -> None:
    """hk 8217: the DB CHECK, not only the schema, bounds a Toss live order."""
    from app.schemas.execution_intent import TOSS_LIVE_STAGE_ONE_NOTIONAL_CENTS

    alters = _hk8354_alters("execution_intents")
    bound = TOSS_LIVE_STAGE_ONE_NOTIONAL_CENTS
    assert f"max_notional_krw <= {bound}" in alters
    assert f"max_quantity * limit_price_krw <= {bound}" in alters


@pytest.mark.parametrize("model", [ExecutionIntent, ExecutionChildRequest])
def test_migration_columns_and_checks_match_the_model(model: type) -> None:
    table: sa.Table = model.__table__  # type: ignore[attr-defined]
    # The table as created plus the subsequent additive CHECK replacements.
    block = (
        _table_block(_render_upgrade(), table.name)
        + _hk5441_alters(table.name)
        + _hk6991_alters(table.name)
        + _hk8004_alters(table.name)
        + _hk8063_alters(table.name)
        + _hk8219_alters(table.name)
        + _hk8354_alters(table.name)
        + _hk8500_alters(table.name)
        + _hk8795_alters(table.name)
        + _hk8793_alters(table.name)
    )
    for column in table.columns:
        assert f"{column.name} " in block, column.name
    checks = [c for c in table.constraints if isinstance(c, sa.CheckConstraint)]
    assert checks
    for check in checks:
        assert str(check.sqltext) in block, str(check.sqltext)
        assert f"CONSTRAINT {check.name} CHECK" in block, check.name
    assert f"ck_{table.name}_ck_" not in block


def test_only_mock_is_allowed_in_the_account_check() -> None:
    assert "account IN ('kis_mock')" in _table_block(
        _render_upgrade(), "execution_intents"
    )


def test_forwarder_pins_mock_on_every_broker_call() -> None:
    tree = ast.parse((PACKAGE / "kis_mock_forwarder.py").read_text())
    broker_calls = {"_place_order_impl", "modify_order_impl", "cancel_order_impl"}
    seen: set[str] = set()
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in broker_calls
        ):
            seen.add(node.func.id)
            pinned = {
                keyword.arg: keyword.value
                for keyword in node.keywords
                if keyword.arg == "is_mock"
            }
            value = pinned["is_mock"]
            assert isinstance(value, ast.Constant) and value.value is True
    assert seen == broker_calls


def test_package_imports_no_broker_client_ledger_or_live_tool_at_module_level() -> None:
    forbidden_prefixes = (
        "app.services.brokers",
        "app.mcp_server",
        "app.services.toss",
        "app.services.kis_live",
        "app.services.execution_ledger",
    )
    for path in PACKAGE.glob("*.py"):
        tree = ast.parse(path.read_text())
        for node in tree.body:
            names: list[str] = []
            if isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            elif isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            for name in names:
                assert not name.startswith(forbidden_prefixes), f"{path.name}: {name}"


def test_only_the_loopback_route_wires_the_gateway_to_a_transport() -> None:
    importers = []
    for path in (ROOT / "app").rglob("*.py"):
        if PACKAGE in path.parents:
            continue
        if "execution_intent_gateway" in path.read_text(encoding="utf-8"):
            importers.append(path.relative_to(ROOT).as_posix())
    assert sorted(importers) == [
        "app/execution_intent_gateway_server.py",
        "app/routers/execution_intent_gateway.py",
    ]
