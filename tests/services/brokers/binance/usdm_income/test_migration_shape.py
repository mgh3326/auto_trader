"""hk 7369 migration shape, rendered offline (no database)."""

from __future__ import annotations

import importlib.util
import io
import re
from pathlib import Path
from typing import Any

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable

from app.models.base import Base
from app.models.binance_usdm_income import BinanceUsdmIncome

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[5]
MIGRATION = ROOT / "alembic/versions/20261129_hk7369_usdm_income.py"


def _load() -> Any:
    spec = importlib.util.spec_from_file_location("hk7369_migration", MIGRATION)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _render(fn: str) -> str:
    module = _load()
    buffer = io.StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql",
        opts={
            "as_sql": True,
            "output_buffer": buffer,
            "target_metadata": Base.metadata,
        },
    )
    with Operations.context(context):
        getattr(module, fn)()
    return buffer.getvalue()


def _lines(ddl: str, prefix: str) -> set[str]:
    return {
        line.strip().rstrip(",")
        for line in ddl.splitlines()
        if line.strip().startswith(prefix)
    }


def _columns(ddl: str) -> set[str]:
    # Column lines start with the column name; every other rendered line
    # (constraints, the CREATE header, the closing paren) is skipped. The ""
    # prefix must NOT be here — it matched every line and made the set
    # comparison vacuous.
    skip = ("CONSTRAINT", "CREATE", "PRIMARY", "UNIQUE", "FOREIGN", "CHECK", ")")
    return {
        line.strip().split()[0]
        for line in ddl.splitlines()
        if line.strip() and not line.strip().startswith(skip)
    }


def _table(sql: str, table: str) -> str:
    start = sql.index(f"CREATE TABLE review.{table} (")
    return sql[start : sql.index(";", start)]


def test_migration_matches_the_orm_model() -> None:
    migration = _table(_render("upgrade"), "binance_usdm_income")
    orm = str(
        CreateTable(BinanceUsdmIncome.__table__).compile(dialect=postgresql.dialect())
    )
    migration_columns = _columns(migration)
    assert migration_columns  # a vacuous empty set must never pass
    assert migration_columns == _columns(orm)
    assert {
        "id",
        "tran_id",
        "income_type",
        "income",
        "asset",
        "income_time",
        "signal_key",
        "attribution",
    } <= migration_columns
    assert _lines(migration, "CONSTRAINT") == _lines(orm, "CONSTRAINT")


def test_upgrade_is_additive_with_a_conditional_app_grant() -> None:
    sql = _render("upgrade")
    upper = sql.upper()
    assert "DROP TABLE" not in upper and "DROP COLUMN" not in upper
    assert not re.search(r"ALTER TABLE (?!review\.binance_usdm_income)", upper)
    # Hard rule 18: the Stage 4 role may be absent in dev/CI, and no DELETE.
    grant = sql[sql.index("DO $$ BEGIN IF EXISTS (SELECT 1 FROM pg_roles") :]
    assert "rolname = 'at_app'" in grant
    assert "GRANT SELECT, INSERT ON review.binance_usdm_income" in grant
    assert "review.binance_usdm_income_id_seq TO at_app" in grant
    assert "DELETE" not in grant.upper() and "TRUNCATE" not in grant.upper()


def test_upgrade_creates_the_append_only_triggers() -> None:
    sql = _render("upgrade")
    for needle in (
        "trg_binance_usdm_income_append_only",
        "trg_binance_usdm_income_no_truncate",
        "BEFORE UPDATE OR DELETE ON review.binance_usdm_income",
        "BEFORE TRUNCATE ON review.binance_usdm_income",
        "binance_usdm_income_reject_mutation",
        "restrict_violation",
    ):
        assert needle in sql


def test_downgrade_locks_and_refuses_before_dropping() -> None:
    sql = _render("downgrade")
    assert "LOCK TABLE review.binance_usdm_income" in sql
    assert "RAISE EXCEPTION" in sql and "restrict_violation" in sql
    assert sql.index("LOCK TABLE") < sql.index("RAISE EXCEPTION")
    assert sql.index("RAISE EXCEPTION") < sql.index("DROP TABLE")


def test_bootstrap_loads_the_guard_ddl_from_the_migration() -> None:
    from tests._schema_bootstrap import _DDL_STATEMENTS

    for statement in _load().GUARD_DDL:
        assert statement in _DDL_STATEMENTS
