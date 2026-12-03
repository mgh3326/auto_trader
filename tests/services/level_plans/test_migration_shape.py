"""hk 7464 migration shape, rendered offline (no database)."""

from __future__ import annotations

import importlib.util
import io
from pathlib import Path
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable

from app.models.base import Base
from app.models.level_plan import batches, plans
from app.services.level_plans import vocabulary

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[3]
MIGRATION = ROOT / "alembic/versions/20261130_hk7464_level_plans.py"


def _load() -> Any:
    spec = importlib.util.spec_from_file_location("hk7464_migration", MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _render(fn: str) -> str:
    module = _load()
    buffer = io.StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql",
        opts={
            "as_sql": True,
            "output_buffer": buffer,
            "target_metadata": Base.metadata,
        },
    )
    with Operations.context(context):
        getattr(module, fn)()
    return buffer.getvalue()


def _columns(ddl: str) -> set[str]:
    skip = ("CONSTRAINT", "CREATE", "PRIMARY", "UNIQUE", "FOREIGN", "CHECK", ")")
    return {
        line.strip().split()[0]
        for line in ddl.splitlines()
        if line.strip() and not line.strip().startswith(skip)
    }


def _table(sql: str, table: str) -> str:
    start = sql.index(f"CREATE TABLE {table} (")
    return sql[start : sql.index(";", start)]


def _v2_columns() -> set[str]:
    spec = importlib.util.spec_from_file_location(
        "hk8002_columns", ROOT / "alembic/versions/20261202_hk8002_plan_v2.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return set(module.NEW_COLUMNS)


@pytest.mark.parametrize(
    ("name", "model"),
    [("level_plan_batches", batches), ("level_plans", plans)],
)
def test_migration_matches_the_orm_model(name: str, model: Any) -> None:
    rendered = _table(_render("upgrade"), name)
    orm = str(CreateTable(model).compile(dialect=postgresql.dialect()))
    # hk 8002 added the v2 columns to ``level_plans`` in its own revision; the
    # creating revision plus that one describe the model.
    # hk 8003 added ``price_params``.
    later = _v2_columns() | {"price_params"} if name == "level_plans" else set()
    assert _columns(rendered) | later == _columns(orm)


def test_market_symbol_check_matches_the_migration() -> None:
    """The ORM CHECK and the migration CHECK must not drift apart.

    A conjunction here rejects every row (a row belongs to one market), so the
    rendered ORM text has to contain the migration's expression verbatim.
    """
    module = _load()
    rendered = " ".join(
        str(CreateTable(plans).compile(dialect=postgresql.dialect())).split()
    )
    expected = " ".join(module.MARKET_SYMBOL_CHECK.split())
    assert expected in rendered


def _exclusion_sql(fn: str) -> str:
    spec = importlib.util.spec_from_file_location(
        "hk8005_migration", ROOT / "alembic/versions/20261202_hk8005_plan_excluded.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    buffer = io.StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql",
        opts={"as_sql": True, "output_buffer": buffer},
    )
    with Operations.context(context):
        getattr(module, fn)()
    return buffer.getvalue()


def _array_codes(sql: str) -> tuple[str, ...]:
    start = sql.index("rationale_codes <@ ARRAY[") + len("rationale_codes <@ ARRAY[")
    end = sql.index("]::text[]", start)
    return tuple(item.strip().strip("'") for item in sql[start:end].split(","))


def test_vocabulary_matches_the_migration_literals() -> None:
    module = _load()
    assert tuple(module.MARKET_VALUES) == vocabulary.MARKETS
    # hk 7464 created the CHECK; hk 8005 widened it by one code (hk 8003 adds a
    # later one, pinned in test_migration_v2_rule_shape).
    previous = tuple(module.RATIONALE_VALUES)
    cut = vocabulary.RATIONALE_CODES.index("scoring_run_excluded")
    assert previous == vocabulary.RATIONALE_CODES[:cut]
    assert "scoring_run_excluded" in vocabulary.WATCH_REASONS
    assert (
        _array_codes(_exclusion_sql("upgrade")) == vocabulary.RATIONALE_CODES[: cut + 1]
    )
    assert _array_codes(_exclusion_sql("downgrade")) == previous


def test_the_widening_finds_the_check_by_definition_and_refuses_downgrade() -> None:
    up = _exclusion_sql("upgrade")
    assert "pg_get_constraintdef(oid) LIKE" in up
    assert "FROM pg_constraint" in up
    assert "ck_level_plans_rationale_codes" in up
    down = _exclusion_sql("downgrade")
    assert "refusing to downgrade" in down
    assert down.index("refusing to downgrade") < down.index("DROP CONSTRAINT")


def test_guard_ddl_refuses_updates_and_truncates() -> None:
    module = _load()
    text = "\n".join(module.GUARD_DDL)
    for table in module.TABLES:
        assert f"BEFORE UPDATE OR DELETE ON {table}" in text
        assert f"BEFORE TRUNCATE ON {table}" in text
    assert "insert-only" in text


def test_grants_are_conditional_on_the_app_role() -> None:
    module = _load()
    grant = "\n".join(module.GRANT_DDL)
    assert "pg_roles WHERE rolname = 'at_app'" in grant
    assert "GRANT SELECT, INSERT ON public.level_plans TO at_app" in grant
    assert "GRANT SELECT, INSERT ON public.level_plan_batches TO at_app" in grant


def test_downgrade_refuses_to_drop_records() -> None:
    source = MIGRATION.read_text()
    assert "refusing to downgrade" in source
    assert "LOCK TABLE public." in source
