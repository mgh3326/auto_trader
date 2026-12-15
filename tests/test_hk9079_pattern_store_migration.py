"""Offline migration shape for the append-only chart-pattern store (hk 9079)."""

from __future__ import annotations

import re
from typing import Any

import pytest
from alembic.script import ScriptDirectory

from scripts.export_market_data_schema import ROOT, offline_sql

pytestmark = pytest.mark.unit

REVISION = "20261215_hk9079_pattern_store"
PREVIOUS = "20261215_hk9050_barlab_input"
TABLES = (
    "public.chart_pattern_runs",
    "public.chart_pattern_events",
    "public.chart_pattern_stats",
)
KINDS = {
    "diamond_top",
    "diamond_bottom",
    "cup_handle",
    "inverse_cup_handle",
    "head_shoulders",
    "inverse_head_shoulders",
    "ascending_triangle",
    "descending_triangle",
    "symmetric_triangle",
    "rising_wedge",
    "falling_wedge",
    "rectangle",
    "bull_flag",
    "bear_flag",
    "bull_pennant",
    "bear_pennant",
    "double_top",
    "double_bottom",
}


def _migration():
    return ScriptDirectory(str(ROOT / "alembic")).get_revision(REVISION).module


class _Connection:
    def __init__(self, populated: str | None = None) -> None:
        self.populated = populated
        self.statements: list[str] = []

    def execute(self, statement: Any) -> _Result:
        sql = str(statement)
        self.statements.append(sql)
        return _Result(int(self.populated == sql.removeprefix("SELECT count(*) FROM ")))


class _Result:
    def __init__(self, count: int) -> None:
        self.count = count

    def scalar_one(self) -> int:
        return self.count


class _Op:
    def __init__(self, connection: _Connection) -> None:
        self.connection = connection
        self.statements: list[str] = []

    def get_bind(self) -> _Connection:
        return self.connection

    def execute(self, statement: Any) -> None:
        self.statements.append(str(statement))


def test_revision_is_additive_and_follows_the_current_head() -> None:
    directory = ScriptDirectory(str(ROOT / "alembic"))
    migration = directory.get_revision(REVISION)
    assert migration.down_revision == PREVIOUS
    assert len(migration.revision) <= 32
    heads = directory.get_heads()
    assert len(heads) == 1
    assert REVISION in {
        step.revision for step in directory.iterate_revisions(heads[0], None)
    }


def test_tables_store_the_closed_chart_pattern_shape() -> None:
    migration = _migration()
    sql = "\n".join(
        (migration._CREATE_RUNS, migration._CREATE_EVENTS, migration._CREATE_STATS)
    )
    for table in TABLES:
        assert f"CREATE TABLE {table}" in sql
    for market in ("kr", "us", "upbit", "binance"):
        assert f"'{market}'" in sql
    for timeframe in ("1d", "4h", "1h"):
        assert f"'{timeframe}'" in sql
    assert {kind for kind in KINDS if f"'{kind}'" in sql} == KINDS
    for state in (
        "forming",
        "squeeze",
        "broke_up",
        "broke_down",
        "retest",
        "failed",
        "target_reached",
        "stopped",
    ):
        assert f"'{state}'" in sql
    assert "computed_at TIMESTAMPTZ NOT NULL DEFAULT now()" in sql
    assert "FOREIGN KEY" not in migration._CREATE_EVENTS  # inline FK to runs
    assert "REFERENCES public.chart_pattern_runs (id)" in migration._CREATE_EVENTS
    assert "REFERENCES public.chart_pattern_runs (id)" in migration._CREATE_STATS
    assert "breakout_at IS NULL" in migration._CREATE_EVENTS
    assert "state IN ('forming', 'squeeze')" in migration._CREATE_EVENTS
    assert "state NOT IN ('forming', 'squeeze')" in migration._CREATE_EVENTS
    assert "uq_chart_pattern_events UNIQUE" in migration._CREATE_EVENTS
    for column in (
        "breakout_level",
        "target",
        "stop_tight",
        "stop_wide",
        "height",
        "positive_return_20_share",
        "median_return_20",
        "baseline_median_return_20",
        "target_before_tight_stop_rate",
        "target_before_wide_stop_rate",
        "median_planned_rr_tight",
        "median_planned_rr_wide",
        "cost_bps",
        "expectancy_r_tight",
        "expectancy_r_wide",
    ):
        assert re.search(rf"\b{column} NUMERIC(?:,|\n)", sql)
    assert "reasons JSONB NOT NULL" in migration._CREATE_STATS


def test_every_table_rejects_row_mutation_and_truncate() -> None:
    migration = _migration()
    guard_sql = "\n".join(migration.GUARD_DDL)
    assert "USING ERRCODE = 'restrict_violation'" in guard_sql
    for table in TABLES:
        name = table.split(".", 1)[1]
        assert f"BEFORE UPDATE OR DELETE ON {table}" in guard_sql
        assert f"BEFORE TRUNCATE ON {table}" in guard_sql
        assert f"trg_{name}_insert_only" in guard_sql
        assert f"trg_{name}_no_truncate" in guard_sql


def test_grants_are_conditional_and_limited_to_the_requested_roles() -> None:
    upgrade = offline_sql(_migration())
    expected = {
        *((f"SELECT, INSERT ON TABLE {table}", "at_barlab_writer") for table in TABLES),
        *(
            (f"SELECT ON TABLE {table}", role)
            for table in TABLES
            for role in ("at_barlab_reader", "at_factortrail_reader", "at_app")
        ),
        *(
            (f"USAGE, SELECT ON SEQUENCE public.{name}_id_seq", "at_barlab_writer")
            for name in (
                "chart_pattern_runs",
                "chart_pattern_events",
                "chart_pattern_stats",
            )
        ),
    }
    grants = re.findall(r"\bGRANT\s+(.+?)\s+TO\s+(\w+);", upgrade)
    assert set(grants) == expected
    assert len(grants) == len(expected)
    for role, login in (
        ("at_barlab_writer", "barlab_writer_login"),
        ("at_barlab_reader", "barlab_reader_login"),
        ("at_factortrail_reader", "factortrail_board_login"),
    ):
        assert f"rolname = '{role}'" in upgrade
        assert f"rolname = '{login}'" in upgrade
        assert "group or login is absent" in upgrade
        assert f"{role} must be a NOLOGIN NOINHERIT unprivileged group" in upgrade
    assert "rolname = 'at_app'" in upgrade
    assert "ALL TABLES IN SCHEMA" not in upgrade
    assert "ALTER DEFAULT PRIVILEGES" not in upgrade
    assert not re.search(r"GRANT\s+(?:ALL|UPDATE|DELETE|TRUNCATE)\b", upgrade)


def test_downgrade_refuses_any_rows_before_revoking_or_dropping(monkeypatch) -> None:
    migration = _migration()
    connection = _Connection(populated=TABLES[1])
    op = _Op(connection)
    monkeypatch.setattr(migration, "op", op)
    with pytest.raises(RuntimeError, match="chart_pattern_events contains records"):
        migration.downgrade()
    assert connection.statements == [
        f"LOCK TABLE {TABLES[0]} IN ACCESS EXCLUSIVE MODE",
        f"SELECT count(*) FROM {TABLES[0]}",
        f"LOCK TABLE {TABLES[1]} IN ACCESS EXCLUSIVE MODE",
        f"SELECT count(*) FROM {TABLES[1]}",
    ]
    assert op.statements == []


def test_empty_downgrade_revokes_grants_and_drops_tables_in_fk_order(
    monkeypatch,
) -> None:
    migration = _migration()
    connection = _Connection()
    op = _Op(connection)
    monkeypatch.setattr(migration, "op", op)
    migration.downgrade()
    assert op.statements[0].startswith("\n    DO $$")
    assert (
        "REVOKE SELECT, INSERT ON TABLE public.chart_pattern_events FROM at_barlab_writer;"
        in op.statements[0]
    )
    assert op.statements[1:] == [
        "DROP TABLE public.chart_pattern_stats",
        "DROP TABLE public.chart_pattern_events",
        "DROP TABLE public.chart_pattern_runs",
        "DROP FUNCTION public.chart_pattern_reject_mutation()",
    ]
