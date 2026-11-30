"""hk 7561: refused entries get their own insert-only table.

The P6 event journal's CHECK is untouched, so a runner from before hk 7561
still reads every event row after an application rollback.
"""

import re
from pathlib import Path
from runpy import run_path

PATH = Path("alembic/versions/20261130_hk7561_p6_entry_blocked.py")


def test_revision_id_fits_and_chains_after_the_previous_head() -> None:
    module = run_path(str(PATH))
    assert module["revision"] == "20261130_hk7561_p6_entry_block"
    assert len(module["revision"]) <= 32
    assert module["down_revision"] == "20261130_hk7545_early"


def test_event_journal_is_not_altered() -> None:
    code = PATH.read_text().split('"""', 2)[2]  # after the module docstring
    assert "kis_us_daymarket_pilot_events" not in code
    assert "ALTER TABLE" not in code


def test_new_table_is_insert_only_and_granted_select_insert() -> None:
    source = PATH.read_text()
    assert (
        "BEFORE UPDATE OR DELETE ON review.kis_us_daymarket_pilot_entry_blocks"
        in source
    )
    assert "BEFORE TRUNCATE ON review.kis_us_daymarket_pilot_entry_blocks" in source
    assert "review.kis_us_daymarket_reject_mutation()" in source
    assert (
        "GRANT SELECT, INSERT ON review.kis_us_daymarket_pilot_entry_blocks TO at_app"
        in source
    )
    assert not re.search(r"GRANT[^;]*(UPDATE|DELETE)", source)


def test_downgrade_refuses_to_drop_recorded_entry_blocks() -> None:
    source = PATH.read_text()
    assert "IN ACCESS EXCLUSIVE MODE" in source
    assert (
        "IF EXISTS (SELECT 1 FROM review.kis_us_daymarket_pilot_entry_blocks)" in source
    )
    assert "op.drop_table" in source
    # The shared mutation function is hk 7422's; this downgrade keeps it.
    assert "DROP FUNCTION" not in source


def test_journal_writes_refusals_only_to_the_new_table() -> None:
    journal = Path("app/services/kis_us_daymarket_pilot/journal.py").read_text()
    assert '"review.kis_us_daymarket_pilot_entry_blocks"' in journal
    assert '"entry_blocked"' not in journal
