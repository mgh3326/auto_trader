"""hk 9124 — the revision that adds the liquidity codes to the rationale CHECK."""

from __future__ import annotations

import io
import re
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory

from app.models.level_plan import plans
from app.services.level_plans import vocabulary

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[3]
REVISION = "20261215_hk9124_liquidity_codes"
NEW = ("liquidity_capped", "liquidity_unknown", "illiquid")


def _directory() -> ScriptDirectory:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "alembic"))
    return ScriptDirectory.from_config(config)


def _module():
    return _directory().get_revision(REVISION).module


def _sql(fn: str) -> str:
    buffer = io.StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": buffer}
    )
    with Operations.context(context):
        getattr(_module(), fn)()
    return " ".join(buffer.getvalue().split())


def _array(sql: str) -> tuple[str, ...]:
    found = re.search(r"rationale_codes <@ ARRAY\[(.*?)\]::text\[\]", sql)
    assert found
    return tuple(item.strip().strip("'") for item in found.group(1).split(","))


def test_the_revision_follows_the_previous_head_and_is_the_only_head() -> None:
    module = _module()
    assert module.down_revision == "20261215_hk9058_barlab_snaps"
    heads = _directory().get_heads()
    assert len(heads) == 1
    assert REVISION in {
        r.revision for r in _directory().iterate_revisions(heads[0], None)
    }


def test_the_migration_vocabulary_and_the_model_check_are_the_same_closed_list() -> (
    None
):
    module = _module()
    assert tuple(module.NEW_CODES) == NEW
    assert tuple(module.NEW_RATIONALE_CODES) == vocabulary.RATIONALE_CODES
    assert tuple(module.OLD_RATIONALE_CODES) == vocabulary.RATIONALE_CODES[:-3]
    assert _array(_sql("upgrade")) == vocabulary.RATIONALE_CODES
    assert _array(_sql("downgrade")) == vocabulary.RATIONALE_CODES[:-3]

    rationale = next(
        c for c in plans.constraints if str(c.name) == "ck_level_plans_rationale_codes"
    )
    text = " ".join(str(rationale.sqltext).split())
    found = re.search(r"ARRAY\[(.*?)\]::text\[\]", text)
    assert found
    model = tuple(item.strip().strip("'") for item in found.group(1).split(","))
    assert model == vocabulary.RATIONALE_CODES


def test_the_check_is_found_by_definition_and_downgrade_refuses_rows_that_use_a_code() -> (
    None
):
    up = _sql("upgrade")
    assert "pg_get_constraintdef(oid) LIKE" in up
    assert "ck_level_plans_rationale_codes" in up
    down = _sql("downgrade")
    assert "refusing to downgrade" in down
    assert down.index("refusing to downgrade") < down.index("DROP CONSTRAINT")
    for code in NEW:
        assert f"'{code}'" in down.split("refusing to downgrade")[0]
    assert "reason_code = 'illiquid'" in down
