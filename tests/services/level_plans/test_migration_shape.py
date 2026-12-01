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


@pytest.mark.parametrize(
    ("name", "model"),
    [("level_plan_batches", batches), ("level_plans", plans)],
)
def test_migration_matches_the_orm_model(name: str, model: Any) -> None:
    rendered = _table(_render("upgrade"), name)
    orm = str(CreateTable(model).compile(dialect=postgresql.dialect()))
    assert _columns(rendered) == _columns(orm)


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


def _load_exclusion_migration() -> Any:
    spec = importlib.util.spec_from_file_location(
        "hk8005_migration", ROOT / "alembic/versions/20261202_hk8005_plan_excluded.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_vocabulary_matches_the_migration_literals() -> None:
    module = _load()
    newer = _load_exclusion_migration()
    assert tuple(module.MARKET_VALUES) == vocabulary.MARKETS
    # hk 7464 created the CHECK; hk 8005 widened it by exactly one code.
    assert tuple(module.RATIONALE_VALUES) == newer.PREVIOUS_VALUES
    assert tuple(newer.RATIONALE_VALUES) == vocabulary.RATIONALE_CODES
    assert vocabulary.RATIONALE_CODES[-1] == newer.NEW_CODE == "scoring_run_excluded"
    assert newer.NEW_CODE in vocabulary.WATCH_REASONS


def test_the_widening_finds_the_check_by_definition_and_refuses_downgrade() -> None:
    newer = _load_exclusion_migration()
    drop, add = newer._replace(newer.RATIONALE_VALUES)
    assert "pg_get_constraintdef(oid) LIKE '%rationale_codes <@%'" in drop
    assert "'scoring_run_excluded'" in add
    assert "ck_level_plans_rationale_codes" in add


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
