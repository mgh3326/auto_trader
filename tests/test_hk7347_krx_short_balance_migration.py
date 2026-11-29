"""Migration shape for the KRX short-balance research table (hk 7347)."""

from pathlib import Path

import pytest

pytestmark = pytest.mark.unit
MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "alembic"
    / "versions"
    / "20261129_hk7347_krx_short_bal.py"
)


def test_migration_is_additive_marked_and_chained_after_the_current_head() -> None:
    text = MIGRATION.read_text()
    assert "# expand-contract: contract-step 7347" in text
    assert (
        'down_revision: str | Sequence[str] | None = "20261129_hk7303_squeeze_v4"'
        in text
    )
    assert "op.drop_table(_TABLE)" in text  # downgrade only, guarded by the row check


def test_guards_grants_and_downgrade_refusal_are_present() -> None:
    text = MIGRATION.read_text()
    assert "is insert-only" in text
    assert "BEFORE UPDATE OR DELETE" in text
    assert "BEFORE TRUNCATE" in text
    assert "IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app')" in text
    assert "refusing to downgrade" in text


def test_ci_schema_bootstrap_installs_the_insert_only_guard() -> None:
    # CI builds the schema from the ORM model and then runs _DDL_STATEMENTS; without
    # the trigger statements there, UPDATE and DELETE succeed and the DB tests fail.
    from tests._schema_bootstrap import _DDL_STATEMENTS, SCHEMA_BOOTSTRAP_VERSION

    joined = "\n".join(_DDL_STATEMENTS)
    assert "CREATE TRIGGER trg_kr_krx_short_balance_daily_insert_only" in joined
    assert "CREATE TRIGGER trg_kr_krx_short_balance_daily_no_truncate" in joined
    assert SCHEMA_BOOTSTRAP_VERSION >= 84
