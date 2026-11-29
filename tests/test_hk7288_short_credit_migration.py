"""Migration shape for the KR short/lending/credit tables (hk 7288)."""

from pathlib import Path

import pytest

pytestmark = pytest.mark.unit
MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "alembic"
    / "versions"
    / "20261129_hk7288_short_credit.py"
)


def test_migration_is_additive_marked_and_chained_after_the_current_head() -> None:
    text = MIGRATION.read_text()
    assert "# expand-contract: contract-step 7288" in text
    assert 'down_revision: str | None = "20261129_hk7266_squeeze_timing"' in text
    assert "DROP TABLE" not in text.upper().replace("OP.DROP_TABLE(TABLE)", "")


def test_downgrade_refuses_when_rows_exist_and_grants_are_conditional() -> None:
    text = MIGRATION.read_text()
    assert "refusing to downgrade" in text
    assert "IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app')" in text
    assert "trg_" in text and "insert_only" in text and "no_truncate" in text
