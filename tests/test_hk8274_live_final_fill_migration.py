"""Migration shape for the live KIS final-fill evidence (hk 8274), offline.

Additive, append-only for every role, conditionally granted to ``at_app``, one head,
and a downgrade that refuses while rows exist. The PostgreSQL round trip is CI's.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
REVISION = "20261204_hk8274_final_fill"
MIGRATION = ROOT / "alembic/versions/20261204_hk8274_live_final_fill.py"


def _module() -> Any:
    spec = importlib.util.spec_from_file_location("hk8274_migration", MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Recorder:
    def __init__(self) -> None:
        self.tables: list[str] = []
        self.statements: list[str] = []
        self.dropped: list[str] = []

    def create_table(self, name: str, *_: Any, **__: Any) -> None:
        self.tables.append(name)

    def execute(self, statement: Any) -> None:
        self.statements.append(str(statement))

    def drop_table(self, name: str, **_: Any) -> None:
        self.dropped.append(name)


def _run(step: str) -> _Recorder:
    module = _module()
    recorder = _Recorder()
    module.op = recorder
    getattr(module, step)()
    return recorder


def test_upgrade_is_additive_append_only_and_conditionally_granted() -> None:
    recorder = _run("upgrade")
    assert recorder.tables == ["kis_live_final_fill_evidence"]
    sql = "\n".join(recorder.statements)
    assert "BEFORE UPDATE OR DELETE OR TRUNCATE" in sql
    assert "IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'at_app')" in sql
    assert "GRANT SELECT, INSERT ON review.kis_live_final_fill_evidence" in sql
    assert "UPDATE" not in sql.split("GRANT", 1)[1].split("ON review", 1)[0]


def test_downgrade_refuses_while_rows_exist() -> None:
    recorder = _run("downgrade")
    sql = "\n".join(recorder.statements)
    first_drop = recorder.statements.index(
        next(s for s in recorder.statements if "RAISE EXCEPTION" in s)
    )
    assert "LOCK TABLE review.kis_live_final_fill_evidence" in recorder.statements[0]
    assert first_drop == 1 and "IF EXISTS (SELECT FROM" in sql
    assert recorder.dropped == ["kis_live_final_fill_evidence"]


def test_one_head_follows_the_live_forwarder() -> None:
    script = ScriptDirectory.from_config(Config(str(ROOT / "alembic.ini")))
    heads = script.get_heads()
    assert len(heads) == 1, heads
    assert any(
        revision.revision == REVISION
        for revision in script.iterate_revisions("heads", "base")
    )
    assert script.get_revision(REVISION).down_revision == (
        "20261203_hk8219_kis_live_intent"
    )
    assert script.get_revision("20261204_hk8354_toss_live_intent").down_revision == (
        "20261204_hk8394_mdata_holdings"
    )
