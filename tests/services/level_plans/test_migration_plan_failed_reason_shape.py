"""hk 8494 — the revision that adds ``plan_computation_failed`` to the rationale CHECK."""

from __future__ import annotations

import importlib.util
from pathlib import Path

from app.services.level_plans import vocabulary

ROOT = Path(__file__).resolve().parents[3]
PATH = ROOT / "alembic" / "versions" / "20261205_hk8494_plan_failed_reason.py"


def _load():
    spec = importlib.util.spec_from_file_location("hk8494_plan_failed", PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_revision_follows_hk_8471_and_is_the_one_head() -> None:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    module = _load()
    assert module.down_revision == "20261205_hk8471_order_requests"
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "alembic"))
    directory = ScriptDirectory.from_config(config)
    heads = directory.get_heads()
    assert heads == [module.revision]


def test_the_codes_are_the_vocabulary_with_the_new_code_last() -> None:
    module = _load()
    assert tuple(module.NEW_RATIONALE_CODES) == vocabulary.RATIONALE_CODES
    assert module.NEW_CODE == "plan_computation_failed"
    assert module.NEW_RATIONALE_CODES[-1] == module.NEW_CODE
    assert tuple(module.OLD_RATIONALE_CODES) == vocabulary.RATIONALE_CODES[:-1]
    assert module.NEW_CODE in vocabulary.WATCH_REASONS
