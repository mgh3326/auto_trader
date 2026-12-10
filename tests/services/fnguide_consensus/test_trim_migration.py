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
    # hk 8657 chains its retirement migrations right after this one.
    assert [p.name for p in others] == ["20261210_hk8657_short_bal_trim.py"], (
        "this migration is no longer the head; re-check its base"
    )


def test_carries_the_contract_marker_for_the_data_deletes() -> None:
    assert re.search(r"^# expand-contract: contract-step 8658$", SOURCE, re.M)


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


# --- hk 8658: interruption safety -------------------------------------------------


class _FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def __iter__(self):
        return iter(self._rows)

    def one(self):
        return self._rows[0]


class _Interrupted(Exception):
    pass


class _FakeConn:
    """Models fnguide_snapshots / fnguide_values; a statement is atomic.

    A statement text that deletes values AND snapshots together is applied as one
    step; separate statements are applied one at a time. ``fail_at`` raises before
    the n-th statement runs (an interruption between statements).
    """

    def __init__(self, snapshots, values, unchanged, fail_at=None):
        self.snapshots = dict(snapshots)  # id -> (page, status, value_count)
        self.values = dict(values)  # value id -> snapshot id
        self.unchanged = unchanged  # snapshot ids the signature query reports
        self.fail_at = fail_at
        self.calls = 0

    def orphans(self):
        have = set(self.values.values())
        return {
            sid
            for sid, (page, status, count) in self.snapshots.items()
            if page == "Finance"
            and status == "parsed"
            and count > 0
            and sid not in have
        }

    def execute(self, statement, params=None):
        self.calls += 1
        if self.fail_at is not None and self.calls == self.fail_at:
            raise _Interrupted
        text = str(statement)
        params = params or {}
        if "SELECT DISTINCT symbol" in text:
            return _FakeResult([("S",)])
        if "min(id), max(id)" in text:
            ids = list(self.snapshots) or [0]
            return _FakeResult([(min(ids), max(ids))])
        if "lag(sig)" in text:
            return _FakeResult(
                [(i,) for i in sorted(self.unchanged) if i in self.snapshots]
            )
        if "WITH gone AS" in text:
            gone = set(params["ids"])
            self.values = {k: v for k, v in self.values.items() if v not in gone}
            self.snapshots = {k: v for k, v in self.snapshots.items() if k not in gone}
        elif "DELETE FROM public.fnguide_values WHERE snapshot_id" in text:
            gone = set(params["ids"])
            self.values = {k: v for k, v in self.values.items() if v not in gone}
        elif "DELETE FROM public.fnguide_snapshots WHERE id" in text:
            gone = set(params["ids"])
            self.snapshots = {k: v for k, v in self.snapshots.items() if k not in gone}
        elif "NOT EXISTS" in text and "DELETE FROM public.fnguide_snapshots" in text:
            for sid in self.orphans():
                if params["low"] <= sid < params["high"]:
                    del self.snapshots[sid]
        return _FakeResult([])


def _state():
    snapshots = dict.fromkeys((1, 2, 3), ("Finance", "parsed", 2))
    values = {10 * i + n: i for i in (1, 2, 3) for n in (0, 1)}
    return snapshots, values


def test_interrupting_phase_b_never_leaves_a_snapshot_without_values() -> None:
    clean = _FakeConn(*_state(), unchanged={2, 3})
    MODULE._delete_unchanged_snapshots(clean)
    total_calls = clean.calls
    assert set(clean.snapshots) == {1} and clean.orphans() == set()

    for fail_at in range(1, total_calls + 1):
        conn = _FakeConn(*_state(), unchanged={2, 3}, fail_at=fail_at)
        with pytest.raises(_Interrupted):
            MODULE._delete_unchanged_snapshots(conn)
        assert conn.orphans() == set(), f"orphan after interruption at {fail_at}"


def test_phase_b_deletes_snapshots_and_values_in_one_statement() -> None:
    sql = MODULE._DELETE_SNAPSHOTS_WITH_VALUES
    assert sql.startswith("WITH gone AS (")
    assert "DELETE FROM public.fnguide_values WHERE snapshot_id = ANY(:ids)" in sql
    assert "DELETE FROM public.fnguide_snapshots WHERE id = ANY(:ids)" in sql
    body = SOURCE[
        SOURCE.index("def _delete_unchanged_snapshots") : SOURCE.index(
            "def _delete_orphan_finance_snapshots"
        )
    ]
    # symbol list read, unchanged-id read, and exactly one delete
    assert body.count("conn.execute(") == 3
    assert "DELETE FROM" not in body
    assert "_DELETE_SNAPSHOTS_WITH_VALUES" in body


def test_a_rerun_after_a_partial_old_run_removes_the_orphans_and_converges() -> None:
    snapshots, values = _state()
    # The old code deleted the values of {2, 3} and stopped before their snapshots.
    values = {k: v for k, v in values.items() if v == 1}
    conn = _FakeConn(snapshots, values, unchanged=set())
    assert conn.orphans() == {2, 3}

    MODULE._delete_orphan_finance_snapshots(conn)
    assert set(conn.snapshots) == {1} and conn.orphans() == set()

    again = _FakeConn(dict(conn.snapshots), dict(conn.values), unchanged=set())
    MODULE._delete_orphan_finance_snapshots(again)
    assert again.snapshots == conn.snapshots and again.values == conn.values


def test_orphan_repair_only_targets_parsed_finance_snapshots_without_values() -> None:
    sql = MODULE._ORPHAN_SNAPSHOTS
    assert "s.page = ANY(:pages)" in sql
    assert "s.status = 'parsed' AND s.value_count > 0" in sql
    assert "NOT EXISTS" in sql and "v.snapshot_id = s.id" in sql
    assert MODULE._SKIP_UNCHANGED_PAGES == ["Finance"]


def test_orphans_are_repaired_before_any_other_delete() -> None:
    body = SOURCE[SOURCE.index("def _trim(") : SOURCE.index("def upgrade(")]
    order = [
        body.index(name)
        for name in (
            "_check_shape(conn)",
            "_delete_orphan_finance_snapshots(conn)",
            "_delete_values_outside_kept_list(conn)",
            "_delete_unchanged_snapshots(conn)",
        )
    ]
    assert order == sorted(order)


def test_offline_sql_mode_refuses(monkeypatch) -> None:
    class _Context:
        as_sql = True

        def autocommit_block(self):  # pragma: no cover - must not be reached
            raise AssertionError("offline mode must refuse before running anything")

    class _Op:
        @staticmethod
        def get_context():
            return _Context()

        @staticmethod
        def get_bind():  # pragma: no cover - must not be reached
            raise AssertionError("no connection offline")

    monkeypatch.setattr(MODULE, "op", _Op)
    with pytest.raises(RuntimeError, match="offline"):
        MODULE.upgrade()
