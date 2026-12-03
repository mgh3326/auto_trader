"""Offline checks for the hk 8231 migration and the store's insert-only SQL.

No database: the migration is loaded from its file, its DDL is inspected, and
the downgrade is driven through a fake connection. Live round-trips and the
re-run-inserts-zero-rows check run in CI.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from app.services.kr_swing import store

_MIGRATION = (
    Path(__file__).resolve().parents[3]
    / "alembic"
    / "versions"
    / "20261204_hk8231_kr_swing.py"
)


def _load_migration():
    spec = importlib.util.spec_from_file_location("hk8231_kr_swing", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_chains_on_the_current_head() -> None:
    module = _load_migration()
    assert module.revision == "20261204_hk8231_kr_swing"
    assert module.down_revision == "20261203_hk8221_approval"


def test_guard_refuses_update_delete_and_truncate_on_both_tables() -> None:
    module = _load_migration()
    ddl = "\n".join(module.GUARD_DDL)
    for table in ("kr_swing_signals", "kr_swing_outcomes"):
        assert f"trg_{table}_insert_only ON research.{table}" in ddl
        assert f"trg_{table}_no_truncate ON research.{table}" in ddl
    assert "BEFORE UPDATE OR DELETE" in ddl
    assert "BEFORE TRUNCATE" in ddl
    assert "restrict_violation" in ddl


def test_grants_are_conditional_on_the_roles_existing() -> None:
    source = _MIGRATION.read_text(encoding="utf-8")
    assert "rolname = 'at_app'" in source
    assert "rolname = 'at_factortrail_reader'" in source
    assert "GRANT SELECT, INSERT ON research.kr_swing_signals" in source
    # UPDATE and DELETE are never granted to the application role.
    assert "UPDATE" not in source.split("GRANT SELECT, INSERT")[1].split("END IF")[0]


class _Result:
    def __init__(self, value: object) -> None:
        self._value = value

    def scalar_one(self) -> object:
        return self._value


class _FakeConnection:
    def __init__(self, count: int) -> None:
        self._count = count

    def execute(self, statement: object) -> _Result:
        if "count(*)" in str(statement):
            return _Result(self._count)
        return _Result(None)


def test_downgrade_refuses_when_rows_exist(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_migration()
    monkeypatch.setattr(module.op, "get_bind", lambda: _FakeConnection(1))
    with pytest.raises(RuntimeError, match="contains records"):
        module.downgrade()


def test_store_inserts_are_on_conflict_do_nothing_with_no_update() -> None:
    signal_sql = str(store._INSERT_SIGNAL).upper()
    outcome_sql = str(store._INSERT_OUTCOME).upper()
    assert (
        "ON CONFLICT (RULE_VERSION, SESSION_DATE, SYMBOL, GRP) DO NOTHING" in signal_sql
    )
    assert "ON CONFLICT (SIGNAL_ID, KIND, HORIZON) DO NOTHING" in outcome_sql
    assert "UPDATE" not in signal_sql
    assert "UPDATE" not in outcome_sql
    assert "DELETE" not in signal_sql + outcome_sql
