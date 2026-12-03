"""hk 8003 migration shape, rendered offline (no database)."""

from __future__ import annotations

import importlib.util
import io
import re
from pathlib import Path
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations

from app.models.level_plan import V2_CHECKS, plans
from app.services.level_plans import vocabulary

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[3]
MIGRATION = ROOT / "alembic/versions/20261202_hk8003_plan_v2_rule.py"


def _load() -> Any:
    spec = importlib.util.spec_from_file_location("hk8003_migration", MIGRATION)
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


def test_the_revision_is_the_single_head_after_hk_8012() -> None:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    module = _load()
    assert module.down_revision == "20261202_hk8012_attempts"
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "alembic"))
    directory = ScriptDirectory.from_config(config)
    heads = directory.get_heads()
    # Later migrations may extend the chain; it must stay one line through this one.
    assert len(heads) == 1
    assert module.revision in {
        r.revision for r in directory.iterate_revisions(heads[0], None)
    }


def test_the_new_words_are_the_vocabulary() -> None:
    module = _load()
    assert tuple(module.NEW_TRIGGER_KINDS) == vocabulary.TRIGGER_KINDS
    assert tuple(module.NEW_PRICE_METHODS) == vocabulary.PRICE_METHODS
    # later migrations (hk 8024) append codes; this one ends at long_horizon_hold
    upto = tuple(module.NEW_RATIONALE_CODES)
    assert upto == vocabulary.RATIONALE_CODES[: len(upto)]
    assert upto[-1] == "long_horizon_hold"
    assert "long_horizon_hold" in vocabulary.WATCH_REASONS
    # the widening is additive: the hk 8002 words stay
    assert module.OLD_TRIGGER_KINDS == vocabulary.TRIGGER_KINDS[:2]
    assert module.OLD_PRICE_METHODS == vocabulary.PRICE_METHODS[:1]


def test_the_upgrade_checks_equal_the_model_checks() -> None:
    sql = _sql("upgrade")
    for name in ("v2_trigger_kind", "v2_price_method"):
        expression = " ".join(V2_CHECKS[name].split())
        assert (
            f"ADD CONSTRAINT ck_level_plans_{name} CHECK ({expression}) NOT VALID"
            in sql
        )
        assert f"VALIDATE CONSTRAINT ck_level_plans_{name}" in sql
    rationale = next(
        c for c in plans.constraints if str(c.name) == "ck_level_plans_rationale_codes"
    )
    found = re.search(
        r"ARRAY\[(.*?)\]::text\[\]", " ".join(str(rationale.sqltext).split())
    )
    up = re.search(r"rationale_codes <@ ARRAY\[(.*?)\]::text\[\]", sql)
    assert found and up
    strip = lambda text: tuple(t.strip().strip("'") for t in text.split(","))  # noqa: E731
    # the model carries the latest text (hk 8024 appended codes); this revision's
    # list is its prefix
    assert strip(found.group(1)) == vocabulary.RATIONALE_CODES
    assert strip(up.group(1)) == vocabulary.RATIONALE_CODES[: len(strip(up.group(1)))]
    assert strip(up.group(1))[-1] == "long_horizon_hold"


def test_the_migration_adds_one_nullable_column_and_no_table_grant_or_trigger() -> None:
    sql = _sql("upgrade")
    assert re.findall(r"ADD COLUMN (\w+) (\w+)", sql) == [("price_params", "JSONB")]
    assert plans.c.price_params.nullable
    expression = " ".join(V2_CHECKS["v2_price_params"].split())
    assert (
        f"ADD CONSTRAINT ck_level_plans_v2_price_params CHECK ({expression}) NOT VALID"
        in sql
    )
    for forbidden in (
        "CREATE TABLE",
        "GRANT",
        "CREATE FUNCTION",
        "TRIGGER",
    ):
        assert forbidden not in sql.upper().replace("TRIGGER_", "")
    # the rationale CHECK is found by definition (hk 8005 lesson)
    assert "pg_get_constraintdef(oid) LIKE" in sql


def test_downgrade_refuses_while_a_row_uses_a_new_word_then_restores_the_old_checks() -> (
    None
):
    down = _sql("downgrade")
    guard = down[: down.index("DROP CONSTRAINT")]
    assert guard.count("refusing to downgrade") == 2
    for word in (
        "ask_at_or_below",
        "bid_target_or_stop",
        "limit_at_plan",
        "limit_at_bid",
        "long_horizon_hold",
        "price_params IS NOT NULL",
    ):
        assert word in guard
    assert "trigger_kind IN ('price_at_or_below', 'price_at_or_above')" in down
    assert "price_method IN ('limit_zone')" in down
    assert (
        "long_horizon_hold"
        not in down.split("ADD CONSTRAINT ck_level_plans_rationale")[1]
    )
    assert "DROP COLUMN price_params" in down


def test_the_version_unique_constraint_becomes_a_batch_symbol_constraint() -> None:
    up = _sql("upgrade")
    assert "ADD CONSTRAINT uq_level_plans_batch_symbol UNIQUE (batch_id, symbol)" in up
    assert (
        "CREATE INDEX ix_level_plans_market_symbol_version ON level_plans (market, symbol, plan_version)"
        in up
    )
    assert (
        "UNIQUE (market, symbol, plan_version)" in up
    )  # found by definition, then dropped
    assert up.index("uq_level_plans_batch_symbol") < up.index("DROP CONSTRAINT")
    names = {c.name for c in plans.constraints}
    assert "uq_level_plans_batch_symbol" in names
    assert "uq_level_plans_version" not in names
    down = _sql("downgrade")
    assert "GROUP BY market, symbol, plan_version HAVING count(*) > 1" in down
    assert down.index("share a plan_version") < down.index("DROP CONSTRAINT")
    assert (
        "ADD CONSTRAINT uq_level_plans_version UNIQUE (market, symbol, plan_version)"
        in down
    )
