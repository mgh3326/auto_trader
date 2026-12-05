"""hk 8494 — the revision that adds ``plan_computation_failed`` to the rationale CHECK."""

from __future__ import annotations

import importlib.util
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

from app.services.level_plans import vocabulary

ROOT = Path(__file__).resolve().parents[3]
PATH = ROOT / "alembic" / "versions" / "20261205_hk8494_plan_failed.py"


def _load():
    spec = importlib.util.spec_from_file_location("hk8494_plan_failed", PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_revision_follows_hk_8471() -> None:
    module = _load()
    assert module.down_revision == "20261205_hk8471_order_requests"
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "alembic"))
    directory = ScriptDirectory.from_config(config)
    assert directory.get_revision(module.revision).down_revision == module.down_revision


def test_the_codes_are_the_vocabulary_with_the_new_code_last() -> None:
    module = _load()
    assert (
        tuple(module.NEW_RATIONALE_CODES)
        == vocabulary.RATIONALE_CODES[: len(module.NEW_RATIONALE_CODES)]
    )
    assert module.NEW_CODE == "plan_computation_failed"
    assert module.NEW_RATIONALE_CODES[-1] == module.NEW_CODE
    assert tuple(module.OLD_RATIONALE_CODES) == tuple(module.NEW_RATIONALE_CODES[:-1])
    assert module.NEW_CODE in vocabulary.WATCH_REASONS


def test_accumulation_migration_extends_the_previous_check(monkeypatch) -> None:
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "alembic"))
    directory = ScriptDirectory.from_config(config)
    revision = "20261205_hk8497_accumulation"
    # hk 8499 chains after accumulation, so accumulation is an ancestor of the single head.
    heads = directory.get_heads()
    assert len(heads) == 1
    assert revision in [
        rev.revision for rev in directory.walk_revisions("base", heads[0])
    ]
    module = directory.get_revision(revision).module
    previous = directory.get_revision("20261205_hk8494_plan_failed").module
    assert module.down_revision == previous.revision
    assert module.OLD_RATIONALE_CODES == previous.NEW_RATIONALE_CODES
    assert module.NEW_RATIONALE_CODES == vocabulary.RATIONALE_CODES
    assert module.NEW_CODE not in vocabulary.WATCH_REASONS

    statements = []
    monkeypatch.setattr(module.op, "execute", statements.append)
    module.upgrade()
    assert "cardinality(rationale_codes) > 0" in statements[-1]
    assert "'operator_accumulation'" in statements[-1]

    statements.clear()
    module.downgrade()
    assert "refusing to downgrade" in statements[0]
    assert "'operator_accumulation'" in statements[0]
    assert "'operator_accumulation'" not in statements[-1]
