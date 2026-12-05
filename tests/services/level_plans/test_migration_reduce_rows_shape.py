"""hk 8024 migration shape, rendered offline (no database)."""

from __future__ import annotations

import importlib.util
import io
from pathlib import Path
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.models.level_plan import STATE_FIELDS_CHECK, V2_CHECKS, plans
from app.services.level_plans import vocabulary

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[3]
MIGRATION = ROOT / "alembic/versions/20261202_hk8024_reduce_rows.py"


def _load() -> Any:
    spec = importlib.util.spec_from_file_location("hk8024_migration", MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _sql(direction: str) -> str:
    module = _load()
    buffer = io.StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": buffer}
    )
    with Operations.context(context):
        getattr(module, direction)()
    return " ".join(buffer.getvalue().split())


def test_the_revision_follows_hk_8003_and_the_chain_stays_one_line() -> None:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    module = _load()
    assert module.down_revision == "20261202_hk8003_plan_v2_rule"
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "alembic"))
    directory = ScriptDirectory.from_config(config)
    heads = directory.get_heads()
    assert len(heads) == 1
    assert module.revision in {
        r.revision for r in directory.iterate_revisions(heads[0], None)
    }


def test_the_codes_are_the_tail_of_the_vocabulary() -> None:
    module = _load()
    # later revisions append codes, so this revision's list is a prefix
    upto = tuple(module.NEW_RATIONALE_CODES)
    assert upto == vocabulary.RATIONALE_CODES[: len(upto)]
    assert (
        module.NEW_CODES
        == vocabulary.RATIONALE_CODES[len(module.OLD_RATIONALE_CODES) : len(upto)]
    )
    assert (
        tuple(module.OLD_RATIONALE_CODES)
        == vocabulary.RATIONALE_CODES[: len(module.OLD_RATIONALE_CODES)]
    )
    assert module.OLD_RATIONALE_CODES[-1] == "long_horizon_hold"
    # the reasons a held symbol has no order are watch reasons
    for code in (
        "held_weak_price_basis",
        "held_net_return_below_minimum",
        "held_fully_reserved",
        "held_quantity_unknown",
        "watchlist_side_buy_only",
    ):
        assert code in vocabulary.WATCH_REASONS
    # the two rationale-only codes mark an active row and never stand alone
    for code in ("held_reduce", "held_sell_reservation_unread"):
        assert code in vocabulary.RATIONALE_CODES
        assert code not in vocabulary.WATCH_REASONS


def test_the_new_checks_equal_the_model_checks() -> None:
    module = _load()
    assert " ".join(module.NEW_STATE_FIELDS.split()) == " ".join(
        STATE_FIELDS_CHECK.split()
    )
    assert " ".join(module.REDUCE_BUY_ZONE.split()) == " ".join(
        V2_CHECKS["v2_reduce_buy_zone"].split()
    )
    model = {
        str(c.name): " ".join(str(c.sqltext).split())
        for c in plans.constraints
        if hasattr(c, "sqltext")
    }
    assert model["ck_level_plans_state_fields"] == " ".join(
        module.NEW_STATE_FIELDS.split()
    )
    sql = _sql("upgrade")
    for name, expression in (
        ("state_fields", module.NEW_STATE_FIELDS),
        ("v2_reduce_buy_zone", module.REDUCE_BUY_ZONE),
    ):
        assert (
            f"ADD CONSTRAINT ck_level_plans_{name} CHECK ({' '.join(expression.split())}) NOT VALID"
            in sql
        )
        assert f"VALIDATE CONSTRAINT ck_level_plans_{name}" in sql


def test_a_pre_v2_row_must_still_carry_its_buy_zone() -> None:
    # ``side = 'reduce'`` would be NULL for a row stored before v2, and a CHECK that
    # evaluates to NULL passes; the clause must be NULL-safe.
    module = _load()
    assert "side IS NOT DISTINCT FROM 'reduce'" in module.NEW_STATE_FIELDS
    assert "side = 'reduce'" not in module.NEW_STATE_FIELDS
    assert "side IS DISTINCT FROM 'reduce'" in module.REDUCE_BUY_ZONE


def test_the_old_checks_are_found_by_definition_not_by_name() -> None:
    up = _sql("upgrade").replace("%%", "%")
    assert "pg_get_constraintdef(oid) LIKE '%buy_limit_price IS NOT NULL%'" in up
    assert "pg_get_constraintdef(oid) LIKE '%rationale_codes <@%'" in up


def test_the_downgrade_refuses_while_a_reduce_row_or_a_new_code_exists() -> None:
    down = _sql("downgrade")
    assert "refusing to downgrade" in down
    assert "state = 'active' AND side = 'reduce'" in down
    assert "rationale_codes && ARRAY['held_reduce'" in down
    # and it restores the hk 7464 text
    module = _load()
    assert (
        f"ADD CONSTRAINT ck_level_plans_state_fields CHECK "
        f"({' '.join(module.OLD_STATE_FIELDS.split())}) NOT VALID" in down
    )
    assert "DROP CONSTRAINT IF EXISTS ck_level_plans_v2_reduce_buy_zone" in down


def test_no_column_grant_or_trigger_moves() -> None:
    up = _sql("upgrade")
    for word in ("ADD COLUMN", "GRANT", "CREATE TRIGGER", "CREATE TABLE"):
        assert word not in up
