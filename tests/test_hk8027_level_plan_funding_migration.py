"""Migration shape for the level plan funding record (hk 8027), offline.

The table is append-only, granted conditionally, and one head follows it. Its outcome
CHECK is evaluated by SQLite (the same three-valued logic and syntax) against rows
that must be accepted and rows that must be refused; the PostgreSQL round trip is
``tests/services/execution_intent_gateway/test_level_plan_funding_db.py`` (CI).
"""

from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from alembic.script import ScriptDirectory

from app.services.execution_intent_gateway.level_plan_funding import (
    CASH_REASONS,
    NOT_FUNDED_REASONS,
    OUTCOMES,
)
from scripts.export_market_data_schema import ROOT

pytestmark = pytest.mark.unit

REVISION = "20261202_hk8027_plan_funding"
MIGRATION = ROOT / "alembic/versions/20261202_hk8027_level_plan_funding.py"


def _module() -> Any:
    spec = importlib.util.spec_from_file_location("hk8027_migration", MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Recorder:
    """``op`` stand-in that keeps what ``upgrade`` creates."""

    def __init__(self) -> None:
        self.tables: list[tuple[Any, ...]] = []
        self.statements: list[str] = []
        self.indexes: list[str] = []

    def create_table(self, *args: Any, **kwargs: Any) -> None:
        self.tables.append((args, kwargs))

    def create_index(self, name: str, *_: Any, **__: Any) -> None:
        self.indexes.append(name)

    def execute(self, statement: Any) -> None:
        self.statements.append(str(statement))


def _upgrade() -> tuple[_Recorder, Any]:
    module = _module()
    recorder = _Recorder()
    module.op = recorder
    module.upgrade()
    return recorder, module


def test_one_head_remains_and_both_current_heads_are_merged() -> None:
    directory = ScriptDirectory(str(ROOT / "alembic"))
    assert directory.get_revision(REVISION).down_revision == (
        "20261202_hk8004_level_intent",
        "20261202_hk8034_flow_confirm",
    )
    heads = directory.get_heads()
    assert len(heads) == 1
    assert REVISION in {r.revision for r in directory.iterate_revisions(heads[0], None)}


def test_the_table_is_append_only_additive_and_granted_conditionally() -> None:
    recorder, module = _upgrade()
    text = MIGRATION.read_text()
    assert "# expand-contract: contract-step 8027" in text
    joined = "\n".join(recorder.statements)
    assert "BEFORE UPDATE OR DELETE OR TRUNCATE" in joined
    assert "IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'at_app')" in joined
    assert "GRANT SELECT, INSERT ON review.level_plan_funding_decisions" in joined
    assert "UPDATE ON review.level_plan_funding_decisions" not in joined
    for forbidden in ("DROP ", "ALTER TABLE", "DELETE FROM"):
        assert forbidden not in joined
    assert "cannot downgrade with stored level plan funding decisions" in text
    assert module.down_revision  # a merge of two heads


def _outcome_check() -> str:
    recorder, _ = _upgrade()
    ((args, kwargs),) = recorder.tables
    checks = [a for a in args if isinstance(a, sa.CheckConstraint)]
    named = {c.name: str(c.sqltext) for c in checks}
    assert set(named) == {
        "ck_level_plan_funding_requested_positive",
        "ck_level_plan_funding_outcome",
    }
    assert kwargs["schema"] == "review"
    return named["ck_level_plan_funding_outcome"]


COLUMNS = (
    "outcome",
    "reason",
    "intent_id",
    "cash_krw",
    "cash_read_at",
    "reserved_krw",
    "available_krw",
)


def _accepts(check: str, row: dict[str, Any]) -> bool:
    db = sqlite3.connect(":memory:")
    db.execute(f"CREATE TABLE t ({', '.join(COLUMNS)}, CHECK ({check}))")
    try:
        db.execute(
            f"INSERT INTO t VALUES ({', '.join('?' for _ in COLUMNS)})",
            [row.get(c) for c in COLUMNS],
        )
    except sqlite3.IntegrityError:
        return False
    return True


FUNDED = {
    "outcome": "funded",
    "reason": "reserved",
    "intent_id": "i",
    "cash_krw": 1,
    "cash_read_at": "t",
    "reserved_krw": 0,
    "available_krw": 1,
}
NOT_FUNDED = {**FUNDED, "outcome": "not_funded", "reason": "insufficient_cash"}
NOT_FUNDED["intent_id"] = None
UNKNOWN = {
    "outcome": "cash_unknown",
    "reason": "cash_stale",
}


def test_the_outcome_check_admits_each_shape_and_only_those() -> None:
    check = _outcome_check()
    assert _accepts(check, FUNDED)
    assert _accepts(check, NOT_FUNDED)
    assert _accepts(check, {**NOT_FUNDED, "reason": "behind_unfunded_higher_rank"})
    for reason in CASH_REASONS:
        assert _accepts(check, {**UNKNOWN, "reason": reason})

    # A funded plan names its intent and the cash it read.
    assert not _accepts(check, {**FUNDED, "intent_id": None})
    assert not _accepts(check, {**FUNDED, "cash_krw": None})
    # A plan that was not funded has no intent.
    assert not _accepts(check, {**NOT_FUNDED, "intent_id": "i"})
    # An unknown cash never carries a number: not 0, not a stale figure.
    assert not _accepts(check, {**UNKNOWN, "cash_krw": 0})
    assert not _accepts(check, {**UNKNOWN, "available_krw": 0})
    # Reasons belong to their outcome.
    assert not _accepts(check, {**FUNDED, "reason": "insufficient_cash"})
    assert not _accepts(check, {**NOT_FUNDED, "reason": "cash_stale"})
    assert not _accepts(check, {**UNKNOWN, "reason": "insufficient_cash"})
    assert not _accepts(check, {**UNKNOWN, "reason": "made_up"})
    assert not _accepts(check, {**FUNDED, "outcome": "made_up"})


def test_the_vocabularies_in_the_code_are_the_ones_in_the_check() -> None:
    check = _outcome_check()
    for word in (*OUTCOMES, *NOT_FUNDED_REASONS, *CASH_REASONS, "reserved"):
        assert f"'{word}'" in check, word
    assert Path(MIGRATION).read_text().count("cash_read_failed") == 1
