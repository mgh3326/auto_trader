"""Migration shape for the candidate scoring attempt record (hk 8012)."""

from pathlib import Path

import pytest
from alembic.script import ScriptDirectory

from scripts.export_market_data_schema import ROOT

pytestmark = pytest.mark.unit
REVISION = "20261202_hk8012_attempts"
MIGRATION = ROOT / "alembic/versions/20261202_hk8012_scoring_attempts.py"


def test_revision_chains_after_the_previous_head_and_is_the_only_head() -> None:
    directory = ScriptDirectory(str(ROOT / "alembic"))
    migration = directory.get_revision(REVISION)
    assert migration.down_revision == "20261202_hk8005_plan_excluded"
    assert directory.get_heads() == [REVISION]


def test_table_is_additive_append_only_and_granted_conditionally() -> None:
    text = Path(MIGRATION).read_text()
    assert "# expand-contract: contract-step 8012" in text
    assert "BEFORE UPDATE OR DELETE OR TRUNCATE" in text
    assert "IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'at_app')" in text
    assert "GRANT SELECT, INSERT ON review.candidate_scoring_attempts TO at_app" in text
    # Only SELECT and INSERT: the app role can never rewrite the record.
    assert "UPDATE ON review.candidate_scoring_attempts" not in text
    assert "cannot downgrade with stored candidate scoring attempts" in text
    # A stored attempt names its run; a failed one names its reason and class.
    assert "outcome = 'stored' AND run_id IS NOT NULL" in text
    assert "outcome = 'failed' AND run_id IS NULL" in text
