"""Migration shape for the investor-flow revision/intraday tables (hk 8034)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest
import sqlalchemy as sa

from app.models.kr_market_daily import (
    KRMarketInvestorIntraday,
    KRMarketInvestorNetRevision,
)

pytestmark = pytest.mark.unit
MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "alembic"
    / "versions"
    / "20261202_hk8034_flow_confirm.py"
)


def _load():
    spec = importlib.util.spec_from_file_location("hk8034_migration", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _record_upgrade():
    module = _load()
    tables: dict[str, list] = {}
    executed: list[str] = []
    module.op = SimpleNamespace(
        create_table=lambda name, *items: tables.__setitem__(name, list(items)),
        execute=lambda sql: executed.append(str(sql)),
    )
    module.upgrade()
    return tables, executed


@pytest.mark.parametrize(
    "model", [KRMarketInvestorNetRevision, KRMarketInvestorIntraday]
)
def test_migration_columns_and_primary_key_match_the_orm_model(model) -> None:
    tables, _ = _record_upgrade()
    # Attach the recorded items to a throwaway table so the constraint resolves.
    built = sa.Table(model.__tablename__, sa.MetaData(), *tables[model.__tablename__])
    assert {c.name for c in built.columns} == {c.name for c in model.__table__.columns}
    for column in built.columns:
        orm_column = model.__table__.c[column.name]
        assert column.nullable == orm_column.nullable, column.name
        assert type(column.type) is type(orm_column.type), column.name
    assert [c.name for c in built.primary_key.columns] == [
        c.name for c in model.__table__.primary_key.columns
    ]


def test_revision_basis_is_closed_and_intraday_has_no_basis_column() -> None:
    tables, _ = _record_upgrade()
    checks = {
        c.name: str(c.sqltext)
        for c in tables["kr_market_investor_net_revisions"]
        if isinstance(c, sa.CheckConstraint)
    }
    assert checks["basis"] == "basis IN ('tentative','confirmed')"
    assert "basis" not in {
        c.name
        for c in tables["kr_market_investor_intraday"]
        if isinstance(c, sa.Column)
    }


def test_both_tables_are_insert_only_and_grants_are_conditional() -> None:
    _, executed = _record_upgrade()
    text = "\n".join(executed)
    for table in (
        "kr_market_investor_net_revisions",
        "kr_market_investor_intraday",
    ):
        assert f"trg_{table}_insert_only BEFORE UPDATE OR DELETE ON {table}" in text
        assert f"trg_{table}_no_truncate BEFORE TRUNCATE ON {table}" in text
    assert "IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app')" in text
    assert "GRANT SELECT, INSERT ON" in text and "UPDATE" not in text.split("GRANT")[1]
    # the existing hk 6786 guard function is reused, not redefined
    assert "CREATE OR REPLACE FUNCTION" not in text


def test_migration_is_additive_chained_and_downgrade_refuses_rows() -> None:
    text = MIGRATION.read_text()
    assert "# expand-contract: contract-step 8034" in text
    assert 'down_revision: str | None = "20261202_hk8004_level_intent"' in text
    assert "refusing to downgrade" in text
    assert "DROP FUNCTION" not in text  # the shared guard function stays
    module = _load()
    assert module.revision == "20261202_hk8034_flow_confirm"
