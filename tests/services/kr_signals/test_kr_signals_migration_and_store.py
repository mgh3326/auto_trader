"""Offline checks of the hk 8600 migration and the store's insert-only SQL.

No database: the migration is loaded from its file, its DDL is inspected and the
downgrade is driven through a fake connection. Live round trips (trigger
refusals, first capture kept on re-run, an old version readable after a change)
run in CI in ``test_kr_signals_db.py``.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.services.kr_signals import store
from app.services.kr_signals.definitions import DEFINITIONS_V1, Definition

pytestmark = pytest.mark.unit

_MIGRATION = (
    Path(__file__).resolve().parents[3]
    / "alembic"
    / "versions"
    / "20261209_hk8600_kr_signals.py"
)
_TABLES = ("kr_signal_definitions", "kr_signal_runs", "kr_signal_events")


def _load_migration():
    spec = importlib.util.spec_from_file_location("hk8600_kr_signals", _MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_migration_chains_on_the_current_head() -> None:
    module = _load_migration()
    assert module.revision == "20261209_hk8600_kr_signals"
    assert module.down_revision == "20261209_hk8577_draft_skipped"


def test_every_table_refuses_update_delete_and_truncate_for_every_role() -> None:
    module = _load_migration()
    ddl = "\n".join(module.GUARD_DDL)
    for table in _TABLES:
        assert (
            f"trg_{table}_insert_only BEFORE UPDATE OR DELETE ON research.{table}"
            in ddl
        )
        assert f"trg_{table}_no_truncate BEFORE TRUNCATE ON research.{table}" in ddl
    assert "restrict_violation" in ddl
    # The guard is an unconditional trigger, not a role-specific privilege.
    assert "SECURITY" not in ddl.upper().replace("RESTRICT", "")


def test_app_role_may_only_select_and_insert() -> None:
    module = _load_migration()
    sql = module.APP_GRANT_DDL
    assert "rolname = 'at_app'" in sql
    grant = sql.split("GRANT SELECT, INSERT")[1].split("TO at_app")[0]
    for table in _TABLES:
        assert f"research.{table}" in grant
    assert "UPDATE" not in sql.upper().replace("USAGE", "")
    assert "DELETE" not in sql.upper()


def test_reader_grant_is_an_explicit_select_only_list_gated_on_both_roles() -> None:
    module = _load_migration()
    sql = module.READER_GRANT_DDL
    assert "rolname = 'at_factortrail_reader'" in sql
    assert "rolname = 'factortrail_board_login'" in sql
    assert "GRANT SELECT ON TABLE research.kr_signal_definitions" in sql
    for table in _TABLES:
        assert f"research.{table}" in sql
    assert "RAISE WARNING" in sql  # skipped with a warning when a role is absent
    # No schema-wide, future-table or write grant for the reader.
    upper = sql.upper()
    for forbidden in ("ALL TABLES", "DEFAULT PRIVILEGES", "INSERT", "UPDATE", "DELETE"):
        assert forbidden not in upper
    assert "FROM at_factortrail_reader" in module.READER_REVOKE_DDL


def test_events_reference_a_stored_definition_version() -> None:
    ddl = _load_migration()._CREATE_EVENTS
    assert "FOREIGN KEY (signal, definition_version)" in ddl
    assert "REFERENCES research.kr_signal_definitions (name, version)" in ddl
    assert "UNIQUE (session_date, signal, definition_version, symbol, stage)" in ddl


class _Result:
    def __init__(self, value: object) -> None:
        self._value = value

    def scalar_one(self) -> object:
        return self._value


class _FakeConnection:
    def __init__(self, counts: dict[str, int]) -> None:
        self._counts = counts
        self.statements: list[str] = []

    def execute(self, statement: object) -> _Result:
        sql = str(statement)
        self.statements.append(sql)
        if "count(*)" in sql:
            table = sql.rsplit("FROM ", 1)[1].strip()
            return _Result(self._counts.get(table, 0))
        return _Result(None)


@pytest.mark.parametrize("table", _TABLES)
def test_downgrade_refuses_when_any_table_has_rows(
    monkeypatch: pytest.MonkeyPatch, table: str
) -> None:
    module = _load_migration()
    connection = _FakeConnection({f"research.{table}": 1})
    monkeypatch.setattr(module.op, "get_bind", lambda: connection)
    with pytest.raises(RuntimeError, match="contains records"):
        module.downgrade()


def test_downgrade_acquires_locks_in_writer_order(monkeypatch) -> None:
    module = _load_migration()
    connection = _FakeConnection({f"research.{_TABLES[-1]}": 1})
    monkeypatch.setattr(module.op, "get_bind", lambda: connection)
    with pytest.raises(RuntimeError, match="contains records"):
        module.downgrade()
    locks = [sql for sql in connection.statements if sql.startswith("LOCK TABLE")]
    assert locks == [
        f"LOCK TABLE research.{table} IN ACCESS EXCLUSIVE MODE" for table in _TABLES
    ]


def test_store_inserts_never_update_or_delete() -> None:
    for statement in (
        store._INSERT_DEFINITION,
        store._INSERT_RUN,
        store._INSERT_EVENT,
    ):
        sql = str(statement).upper()
        assert "UPDATE" not in sql
        assert "DELETE" not in sql
    assert (
        "ON CONFLICT (NAME, VERSION) DO NOTHING"
        in str(store._INSERT_DEFINITION).upper()
    )
    assert (
        "ON CONFLICT (SESSION_DATE, SIGNAL, DEFINITION_VERSION, SYMBOL, STAGE)"
        in str(store._INSERT_EVENT).upper()
    )
    assert "DO NOTHING" in str(store._INSERT_EVENT).upper()


class _FakeSession:
    """Answers the definition hash lookup with a chosen stored value."""

    def __init__(self, stored: str | None) -> None:
        self._stored = stored
        self.statements: list[str] = []

    async def execute(self, statement, params=None):
        self.statements.append(str(statement))
        if "SELECT params_sha256" in str(statement):
            return SimpleNamespace(
                scalar_one=lambda: self._stored if self._stored else params["name"]
            )
        return SimpleNamespace()


@pytest.mark.asyncio
async def test_a_definition_whose_stored_hash_differs_is_refused() -> None:
    session = _FakeSession(stored="0" * 64)
    with pytest.raises(store.DefinitionDrift, match="needs a new version"):
        await store.ensure_definitions(session, DEFINITIONS_V1)


@pytest.mark.asyncio
async def test_matching_definitions_are_accepted() -> None:
    class _Matching(_FakeSession):
        async def execute(self, statement, params=None):
            self.statements.append(str(statement))
            if "SELECT params_sha256" in str(statement):
                return SimpleNamespace(
                    scalar_one=lambda: DEFINITIONS_V1[params["name"]].params_sha256
                )
            return SimpleNamespace()

    session = _Matching(stored=None)
    await store.ensure_definitions(session, DEFINITIONS_V1)
    inserts = [s for s in session.statements if "INSERT INTO" in s]
    assert len(inserts) == len(DEFINITIONS_V1)


def test_a_new_version_is_a_different_definition_row() -> None:
    v1 = DEFINITIONS_V1["high52"]
    v2 = Definition(
        name="high52",
        version="v2",
        params={**v1.params, "near_pct": "0.04"},
        inference={},
    )
    assert (v1.name, v1.version) != (v2.name, v2.version)
    assert v1.params_sha256 != v2.params_sha256
