"""hk 7360: static checks of the US premarket forward migration (no database)."""

from __future__ import annotations

import re
from collections.abc import Sequence  # noqa: F401 - used in the asserted text
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

MIGRATION = (
    Path(__file__).resolve().parents[3]
    / "alembic"
    / "versions"
    / "20261129_hk7360_us_pfwd.py"
)


def test_revision_chains_after_the_current_head() -> None:
    source = MIGRATION.read_text()
    assert 'revision: str = "20261129_hk7360_us_pfwd"' in source
    assert (
        'down_revision: str | Sequence[str] | None = "20261129_hk5421_sleeve_kiwoom_us"'
        in source
    )


def test_both_tables_are_created_in_the_research_schema() -> None:
    source = MIGRATION.read_text()
    assert source.count('schema="research"') == 4  # two creates, two drops
    assert '"us_premarket_forward_signals"' in source
    assert '"us_premarket_forward_labels"' in source


def test_triggers_refuse_update_delete_and_truncate_for_both_tables() -> None:
    source = MIGRATION.read_text()
    assert source.count("BEFORE UPDATE OR DELETE ON {SIGNALS}") == 1
    assert source.count("BEFORE UPDATE OR DELETE ON {LABELS}") == 1
    assert "BEFORE TRUNCATE ON" in source
    assert "is insert-only" in source


def test_app_role_grants_are_conditional_and_insert_select_only() -> None:
    source = MIGRATION.read_text()
    assert (
        source.count("IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'at_app')") == 3
    )
    grants = re.findall(r"GRANT ([^;]+?) ON", source)
    assert grants.count("SELECT, INSERT") == 2
    assert "UPDATE" not in " ".join(grants)
    assert "DELETE" not in " ".join(grants)


def test_downgrade_refuses_when_records_exist() -> None:
    source = MIGRATION.read_text()
    assert "refusing to downgrade" in source
    assert "SELECT count(*)" in source


def test_signal_check_pins_the_slot_to_its_segment() -> None:
    source = MIGRATION.read_text()
    assert "decision_slot = 'pre' AND session_segment = 'US_PRE'" in source
    assert "decision_slot = 'regular' AND session_segment = 'US_REGULAR'" in source
    assert "decision_slot = 'post' AND session_segment = 'US_POST'" in source
