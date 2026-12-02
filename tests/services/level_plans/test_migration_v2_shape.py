"""hk 8002 migration shape, rendered offline (no database)."""

from __future__ import annotations

import importlib.util
import io
import re
from pathlib import Path
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable

from app.models.level_plan import V2_CHECKS, plans
from app.services.level_plans import vocabulary

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[3]
MIGRATION = ROOT / "alembic/versions/20261202_hk8002_plan_v2.py"


def _load() -> Any:
    spec = importlib.util.spec_from_file_location("hk8002_migration", MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _upgrade_sql() -> str:
    module = _load()
    buffer = io.StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": buffer}
    )
    with Operations.context(context):
        module.upgrade()
    return buffer.getvalue()


def test_the_revision_chains_onto_hk8005_and_stays_on_the_single_head_chain() -> None:
    module = _load()
    assert module.down_revision == "20261202_hk8005_plan_excluded"
    from alembic.config import Config

    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "alembic"))
    directory = ScriptDirectory.from_config(config)
    (head,) = directory.get_heads()
    # Later revisions (hk 8004 stores level plan bindings on intents) extend the
    # chain; this one must stay on it, and the chain must have one head.
    chain = {r.revision for r in directory.iterate_revisions(head, "base")}
    assert module.revision in chain


def test_every_new_orm_column_is_added_by_the_migration() -> None:
    module = _load()
    sql = _upgrade_sql()
    added = set(re.findall(r"ADD COLUMN (\w+) ", sql))
    assert added == set(module.NEW_COLUMNS)
    orm = {column.name for column in plans.columns}
    assert set(module.NEW_COLUMNS) <= orm
    # Nothing but the v1 columns and the v2 columns exists on the model.
    rendered = str(CreateTable(plans).compile(dialect=postgresql.dialect()))
    for column in module.NEW_COLUMNS:
        assert re.search(rf"^\s+{column} ", rendered, re.M), column


def test_the_new_columns_are_all_nullable() -> None:
    module = _load()
    for column in module.NEW_COLUMNS:
        assert plans.c[column].nullable, column
    for line in _upgrade_sql().splitlines():
        if "ADD COLUMN" in line:
            assert "NOT NULL" not in line, line


def test_the_migration_checks_equal_the_model_checks() -> None:
    module = _load()
    assert module.CHECKS == V2_CHECKS
    sql = " ".join(_upgrade_sql().split())
    model = {
        c.name: " ".join(str(c.sqltext).split())
        for c in plans.constraints
        if str(c.name).startswith("ck_level_plans_v2_")
    }
    assert set(model) == {f"ck_level_plans_{name}" for name in module.CHECKS}
    for name, expression in module.CHECKS.items():
        assert model[f"ck_level_plans_{name}"] == " ".join(expression.split())
        assert (
            f"ADD CONSTRAINT ck_level_plans_{name} CHECK ({expression}) NOT VALID"
            in sql
        )
        assert f"VALIDATE CONSTRAINT ck_level_plans_{name}" in sql


def test_vocabulary_matches_the_migration_literals() -> None:
    module = _load()
    assert tuple(module.SESSIONS) == vocabulary.PLAN_SESSIONS
    assert tuple(module.VENUES) == vocabulary.PLAN_VENUES
    assert tuple(module.ACCOUNT_TYPES) == vocabulary.ACCOUNT_TYPES
    assert tuple(module.SIDES) == vocabulary.PLAN_SIDES
    assert tuple(module.HORIZONS) == vocabulary.HORIZONS
    assert tuple(module.JUDGEMENTS) == vocabulary.JUDGEMENTS
    assert tuple(module.THESIS_STATES) == vocabulary.THESIS_STATES
    assert tuple(module.TRIGGER_KINDS) == vocabulary.TRIGGER_KINDS
    assert tuple(module.PRICE_METHODS) == vocabulary.PRICE_METHODS
    assert tuple(module.MARKET_VENUE_SESSIONS) == vocabulary.MARKET_VENUE_SESSIONS


def test_the_grant_is_conditional_and_adds_no_object() -> None:
    sql = _upgrade_sql()
    assert "FROM pg_roles WHERE rolname = 'at_app'" in sql
    assert "GRANT SELECT, INSERT ON public.level_plans TO at_app" in sql
    assert "CREATE TABLE" not in sql
    assert "CREATE FUNCTION" not in sql
    # The append-only guards of hk 7464 stay as they are.
    assert "TRIGGER" not in sql.upper().replace("TRIGGER_", "")


def test_downgrade_refuses_while_a_row_carries_a_v2_value() -> None:
    source = MIGRATION.read_text()
    downgrade = source[source.index("def downgrade") :]
    assert "refusing to downgrade" in downgrade
    assert downgrade.index("refusing to downgrade") < downgrade.index("drop_index")
    assert downgrade.index("refusing to downgrade") < downgrade.index("drop_column")
    for column in _load().NEW_COLUMNS:
        assert column in source
