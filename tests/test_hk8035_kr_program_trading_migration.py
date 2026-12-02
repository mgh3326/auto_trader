"""Offline shape of the KR program-trading migration (hk 8035)."""

from __future__ import annotations

from pathlib import Path

PATH = Path("alembic/versions/20261202_hk8035_kr_program_trading.py")


def test_migration_is_additive_and_chained_after_the_current_head() -> None:
    source = PATH.read_text()
    assert 'revision: str = "20261202_hk8035_kr_program"' in source
    assert "20261202_hk8004_level_intent" in source
    assert "20261202_hk8034_flow_confirm" in source
    assert "op.create_table(" in source
    assert "op.drop_table(TABLE)" in source


def test_migration_forbids_mutation_and_grants_only_select_and_insert_conditionally() -> (
    None
):
    source = PATH.read_text()
    assert "BEFORE UPDATE OR DELETE ON {TABLE} " in source
    assert "BEFORE TRUNCATE ON {TABLE} " in source
    assert "IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app')" in source
    assert "GRANT SELECT, INSERT ON {TABLE} TO at_app" in source
    assert "GRANT UPDATE" not in source
    assert "GRANT DELETE" not in source


def test_migration_encodes_net_consistency_and_basis_in_the_database() -> None:
    source = PATH.read_text()
    for name in (
        "arbitrage_net_consistent",
        "nonarbitrage_net_consistent",
        "total_net_consistent",
        "basis_matches_period",
        "time_bucket_matches_period",
    ):
        assert f'name="{name}"' in source
    assert "refusing to downgrade" in source
