"""Migration shape and one closed reason vocabulary (hk 7356)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from app.models.upbit_exec_candidates import REASON_VALUES, REASONS_CHECK
from app.services.upbit_exec_candidates import contracts as c

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[3]
MIGRATION = REPO / "alembic" / "versions" / "20261129_hk7356_upbit_exec_candidates.py"


def _migration():
    spec = importlib.util.spec_from_file_location("hk7356_migration", MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_reason_vocabulary_is_one_set_everywhere() -> None:
    migration = _migration()
    assert tuple(migration.REASON_VALUES) == tuple(REASON_VALUES) == c.ALL_REASONS
    assert migration.REASONS_CHECK == REASONS_CHECK


def test_migration_is_additive_insert_only_and_refuses_downgrade_with_rows() -> None:
    text = MIGRATION.read_text(encoding="utf-8")
    assert 'revision: str = "20261129_hk7356_upbit_exec"' in text
    assert (
        'down_revision: str | Sequence[str] | None = "20261129_hk7347_krx_short_bal"'
        in text
    )
    assert "IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app')" in text
    assert "GRANT SELECT, INSERT ON" in text
    assert "GRANT UPDATE" not in text and "GRANT DELETE" not in text
    assert "refusing to downgrade" in text
    guard = "\n".join(_migration().GUARD_DDL)
    for table in ("upbit_exec_candidate_snapshots", "upbit_exec_candidate_rows"):
        assert f"trg_{table}_insert_only BEFORE UPDATE OR DELETE" in guard
        assert f"trg_{table}_no_truncate BEFORE TRUNCATE" in guard


def test_the_ci_schema_bootstrap_loads_the_insert_only_guard() -> None:
    from tests._schema_bootstrap import _DDL_STATEMENTS

    joined = "\n".join(_DDL_STATEMENTS)
    assert "trg_upbit_exec_candidate_rows_insert_only" in joined
    assert "trg_upbit_exec_candidate_snapshots_no_truncate" in joined
