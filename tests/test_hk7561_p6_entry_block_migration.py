"""hk 7561: the P6 journal CHECK widens by exactly ``entry_blocked``."""

from pathlib import Path
from runpy import run_path

PATH = Path("alembic/versions/20261130_hk7561_p6_entry_blocked.py")
P6_TABLE = Path("alembic/versions/20261130_hk7422_kis_us_daymarket_p6.py")


def test_revision_id_fits_and_chains_after_the_previous_head() -> None:
    module = run_path(str(PATH))
    assert module["revision"] == "20261130_hk7561_p6_entry_block"
    assert len(module["revision"]) <= 32
    assert module["down_revision"] == "20261130_hk7545_early"


def test_new_kinds_are_the_original_check_plus_entry_blocked() -> None:
    module = run_path(str(PATH))
    original = P6_TABLE.read_text()
    old = {kind.strip(" '") for kind in module["OLD_KINDS"].split(",")}
    new = {kind.strip(" '") for kind in module["NEW_KINDS"].split(",")}
    for kind in old:
        assert f"'{kind}'" in original
    assert len(old) == 10
    assert new - old == {"entry_blocked"}


def test_downgrade_refuses_to_drop_recorded_entry_blocks() -> None:
    source = PATH.read_text()
    assert "IN ACCESS EXCLUSIVE MODE" in source
    assert "WHERE kind = 'entry_blocked'" in source
    assert "raise RuntimeError" in source


def test_runner_writes_only_kinds_the_check_allows() -> None:
    module = run_path(str(PATH))
    allowed = {kind.strip(" '") for kind in module["NEW_KINDS"].split(",")}
    journal = Path("app/services/kis_us_daymarket_pilot/journal.py").read_text()
    for kind in ("entry_blocked", "position_report", "kill", "claim"):
        assert f'"{kind}"' in journal
        assert kind in allowed
