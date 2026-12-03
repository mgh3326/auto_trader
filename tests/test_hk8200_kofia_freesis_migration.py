"""Migration shape for the KOFIA FreeSIS daily tables (hk 8200)."""

import importlib.util
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit
MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "alembic"
    / "versions"
    / "20261203_hk8200_kofia_freesis.py"
)


def _load():
    spec = importlib.util.spec_from_file_location("hk8200_migration", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_migration_is_additive_marked_and_chained_after_the_current_head() -> None:
    text = MIGRATION.read_text()
    assert "# expand-contract: contract-step 8200" in text
    assert 'down_revision: str | None = "20261202_hk8063_reduce_intent"' in text
    assert len(_load().revision) <= 32  # alembic_version.version_num is VARCHAR(32)


def test_every_table_is_insert_only_for_row_updates_deletes_and_truncate() -> None:
    module = _load()
    ddl = "\n".join(module.GUARD_DDL)
    for table in module._TABLES:
        assert f"trg_{table}_insert_only BEFORE UPDATE OR DELETE ON {table}" in ddl
        assert f"trg_{table}_no_truncate BEFORE TRUNCATE ON {table}" in ddl
    assert "kofia_freesis_reject_mutation" in ddl
    assert "restrict_violation" in ddl


def test_grant_is_conditional_and_select_insert_only() -> None:
    text = MIGRATION.read_text()
    assert "IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app')" in text
    grant = " ".join(
        text.split("GRANT SELECT, INSERT ON")[1].split("; END IF")[0].split()
    )
    assert grant.endswith("TO at_app")
    for table in _load()._TABLES:
        assert table in grant
    assert "UPDATE" not in grant and "DELETE" not in grant


def test_downgrade_refuses_when_any_table_has_rows() -> None:
    text = MIGRATION.read_text()
    assert "ACCESS EXCLUSIVE MODE" in text
    assert "refusing to downgrade" in text


def test_value_columns_match_the_models() -> None:
    from app.models.kofia_freesis import (
        KofiaCreditBalanceDaily,
        KofiaMarketFundsDaily,
        KofiaSecuritiesLendingDaily,
    )

    module = _load()
    for model in (
        KofiaMarketFundsDaily,
        KofiaCreditBalanceDaily,
        KofiaSecuritiesLendingDaily,
    ):
        table = model.__tablename__
        columns = {c.name for c in model.__table__.columns}
        expected = set(module._VALUE_COLUMNS[table]) | {
            "trade_date",
            "null_reasons",
            "source",
            "first_received_at",
        }
        assert columns == expected
