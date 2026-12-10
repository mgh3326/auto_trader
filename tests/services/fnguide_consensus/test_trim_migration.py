"""hk 8654: shape of the cleanup migration (no database)."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest

from app.services.fnguide_consensus.kept_items import (
    KEPT_ITEMS,
    KEPT_WHOLE_SECTIONS,
    RAW_NOT_STORED,
    SKIP_UNCHANGED_PAGES,
)

pytestmark = pytest.mark.unit

MIGRATION = (
    Path(__file__).resolve().parents[3]
    / "alembic"
    / "versions"
    / "20261210_hk8654_fnguide_trim.py"
)
SOURCE = MIGRATION.read_text(encoding="utf-8")


def _load():
    spec = importlib.util.spec_from_file_location("hk8654_fnguide_trim", MIGRATION)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MODULE = _load()


def test_revision_fits_the_version_column_and_matches_the_file_name() -> None:
    assert len(MODULE.revision) <= 32
    assert MIGRATION.stem == MODULE.revision


def test_revises_the_head_it_was_written_on() -> None:
    assert MODULE.down_revision == "20261209_hk8628_tech_rating"
    versions = MIGRATION.parent
    others = [
        p
        for p in versions.glob("*.py")
        if p != MIGRATION
        and re.search(
            rf"""down_revision[^=]*=\s*["']{MODULE.revision}["']""",
            p.read_text(encoding="utf-8"),
        )
    ]
    assert others == [], "this migration is no longer the head; re-check its base"


def test_carries_the_contract_marker_for_the_data_deletes() -> None:
    assert re.search(r"^# expand-contract: contract-step 8654$", SOURCE, re.M)


def test_its_kept_list_is_a_copy_of_the_writers() -> None:
    assert set(MODULE._WHOLE_SECTIONS) == set(KEPT_WHOLE_SECTIONS)
    assert {s: set(i) for s, i in MODULE._KEPT_ITEMS.items()} == {
        s: set(i) for s, i in KEPT_ITEMS.items()
    }
    assert set(MODULE._SKIP_UNCHANGED_PAGES) == set(SKIP_UNCHANGED_PAGES)
    assert MODULE._RAW_NOT_STORED == RAW_NOT_STORED


def test_it_never_updates_finance_or_invest_snapshots() -> None:
    """An UPDATE gives the row a new xmin, which the screener reader joins on."""
    assert SOURCE.count("UPDATE public.") == 1
    body = SOURCE[SOURCE.index("def _null_consensus_raw") : SOURCE.index("def _verify")]
    assert "UPDATE public.fnguide_snapshots" in body
    assert "page = 'Consensus'" in body
    assert "UPDATE public.fnguide_values" not in SOURCE


def test_it_deletes_in_batches_inside_an_autocommit_block() -> None:
    assert "autocommit_block()" in SOURCE
    assert "_ID_WINDOW" in SOURCE and "_SYMBOL_BATCH" in SOURCE
    assert "v.id >= :low AND v.id < :high" in SOURCE
    assert "snapshot_id = ANY(:ids)" in SOURCE


def test_unchanged_snapshots_are_found_against_the_previous_one_of_the_run() -> None:
    sql = MODULE._UNCHANGED_IDS
    assert "lag(sig)" in sql
    assert "PARTITION BY symbol, page ORDER BY observed_date, id" in sql
    # The signature covers exactly what the writer compares.
    for column in (
        "s.status",
        "s.reason",
        "v.section",
        "v.item_name",
        "v.item_code",
        "v.item_qualifier",
        "v.column_key",
        "v.column_label",
        "v.value_text",
        "v.value_reason",
        "v.unit",
        "v.digit",
    ):
        assert column in sql, column


def test_it_refuses_an_unexpected_shape_before_deleting_anything() -> None:
    body = SOURCE[SOURCE.index("def _trim(") : SOURCE.index("def upgrade(")]
    assert body.index("_check_shape(conn)") < body.index("_delete_")
    for guard in (
        "missing columns",
        "unknown page",
        "reports belong to a page",
        "raw_reason is too short",
    ):
        assert guard in SOURCE


def test_downgrade_is_a_documented_no_op() -> None:
    body = SOURCE[SOURCE.index("def downgrade(") :]
    assert "No-op" in body and "op." not in body
