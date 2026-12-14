"""hk 8716: pin the move, the compat views and the grants without a database."""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path

import pytest
from alembic.script import ScriptDirectory

from scripts.export_market_data_schema import REVIEWED_HEAD, ROOT, offline_sql

REVISION = "20261213_hk8716_research_public"
VERSIONS = ROOT / "alembic" / "versions"
READER = "at_factortrail_reader"
WRITER = "at_marketdata_writer"
EXPECTED = {
    "writer": [
        "toss_investor_ranking_snapshots",
        "toss_investor_ranking_rows",
        "toss_sector_tree_versions",
        "toss_sectors",
        "toss_sector_members",
        "toss_sector_ranking_snapshots",
        "toss_sector_ranking_rows",
        "kr_auction_observations",
        "kr_auction_minute_revisions",
        "kr_futures_candles_1m",
    ],
    "reader": [
        "kr_signal_definitions",
        "kr_signal_runs",
        "kr_signal_events",
        "kr_signal_provisional",
        "kr_swing_signals",
        "kr_swing_outcomes",
    ],
    "app": [
        "kr_swing_entries",
        "kr_swing_sessions",
        "tradingview_alerts",
        "tradingview_alert_duplicates",
        "us_premarket_forward_signals",
        "us_premarket_forward_labels",
    ],
}
# The creator migrations of the tables that Factortrail may read (hk 7788 list).
READER_CREATORS = (
    "20261201_hk7826_toss_flow_tables",
    "20261204_hk8231_kr_swing",
    "20261209_hk8600_kr_signals",
    "20261209_hk8601_kr_intraday",
)


def _load(path: Path):
    spec = importlib.util.spec_from_file_location(f"shape_{path.stem}", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


MODULE = _load(VERSIONS / f"{REVISION}.py")
ALL = [name for names in EXPECTED.values() for name in names]


@pytest.fixture(scope="module")
def upgrade_sql() -> str:
    return offline_sql(MODULE)


@pytest.fixture(scope="module")
def downgrade_sql() -> str:
    original = MODULE.upgrade
    MODULE.upgrade = MODULE.downgrade
    try:
        return offline_sql(MODULE)
    finally:
        MODULE.upgrade = original


def test_revision_chain_and_single_head() -> None:
    directory = ScriptDirectory(str(ROOT / "alembic"))
    heads = directory.get_heads()
    # hk 8967 and later migrations extend the chain; it must stay one line
    # through this revision.
    assert len(heads) == 1
    assert REVISION in {
        step.revision for step in directory.iterate_revisions(heads[0], None)
    }
    assert directory.get_revision(REVISION).down_revision == (
        "20261214_hk8926_spot_pilot"
    )
    assert len(REVISION) <= 32
    assert REVIEWED_HEAD == REVISION  # the schema snapshot guard knows this move


def test_table_list_is_exactly_the_reviewed_set() -> None:
    assert {kind: [n for n, k in MODULE.TABLES if k == kind] for kind in EXPECTED} == (
        EXPECTED
    )
    assert len(ALL) == len(set(ALL)) == 22


def test_every_table_moves_and_leaves_a_security_invoker_view(upgrade_sql) -> None:
    moves = re.findall(r"ALTER TABLE research\.(\w+) SET SCHEMA public;", upgrade_sql)
    assert sorted(moves) == sorted(ALL)
    views = re.findall(
        r"CREATE VIEW research\.(\w+) WITH \(security_invoker = true\) "
        r"AS SELECT \* FROM public\.(\w+);",
        upgrade_sql,
    )
    assert sorted(name for name, _ in views) == sorted(set(ALL) - MODULE.BRIDGED)
    assert all(left == right for left, right in views)
    # No data copy: the move is metadata only. The single INSERT lives inside
    # the bridge trigger function and runs only when the old image writes.
    assert upgrade_sql.count("INSERT INTO") == 1
    assert "INSERT INTO public.tradingview_alerts" in upgrade_sql
    assert "COPY " not in upgrade_sql
    # The moves come before the views (a view cannot be created over a moved name).
    assert upgrade_sql.rindex("SET SCHEMA public") < upgrade_sql.index("CREATE VIEW")


def test_bridged_compat_table_keeps_the_named_constraint(upgrade_sql) -> None:
    # research.tradingview_alerts must stay a real table: the previous image
    # inserts through ON CONFLICT ON CONSTRAINT and a view cannot carry one.
    assert (
        "CREATE TABLE research.tradingview_alerts "
        "(LIKE public.tradingview_alerts INCLUDING DEFAULTS)" in upgrade_sql
    )
    assert (
        "ADD CONSTRAINT uq_tradingview_alerts_signal_id UNIQUE (signal_id)"
        in upgrade_sql
    )
    assert (
        "CREATE TRIGGER bridge_tradingview_alerts_to_public BEFORE INSERT "
        "ON research.tradingview_alerts FOR EACH ROW "
        "EXECUTE FUNCTION research.bridge_tradingview_alerts_to_public()" in upgrade_sql
    )
    assert "ON CONFLICT (signal_id) DO NOTHING" in upgrade_sql
    assert "RETURN NULL" in upgrade_sql  # duplicate: outer insert reports 0 rows
    # The forwarded row mirrors everything the caller supplied.
    assert "NEW.received_at" in upgrade_sql
    # The compat table keeps the moved table's insert-only surface.
    assert (
        "CREATE TRIGGER trg_tradingview_alerts_insert_only BEFORE UPDATE OR DELETE "
        "ON research.tradingview_alerts FOR EACH ROW "
        "EXECUTE FUNCTION public.tradingview_alerts_reject_mutation()" in upgrade_sql
    )
    assert (
        "CREATE TRIGGER trg_tradingview_alerts_no_truncate BEFORE TRUNCATE "
        "ON research.tradingview_alerts FOR EACH STATEMENT "
        "EXECUTE FUNCTION public.tradingview_alerts_reject_mutation()" in upgrade_sql
    )


def test_grants_are_copied_from_the_table_never_named(upgrade_sql) -> None:
    for role in (READER, WRITER, "at_app", "factortrail_board_login"):
        assert role not in upgrade_sql
    copies = re.findall(r"aclexplode\(c\.relacl\)", upgrade_sql)
    assert len(copies) == len(ALL)
    assert len(re.findall(r"aclexplode\(a\.attacl\)", upgrade_sql)) == len(ALL)
    for name in ALL:
        assert f"c.oid = 'public.{name}'::regclass" in upgrade_sql
        assert f"ON TABLE research.{name} TO" in upgrade_sql
    # Only the privileges the moved tables carry are copied; nothing wider.
    for privilege_list in re.findall(r"privilege_type IN \(([^)]*)\)", upgrade_sql):
        assert set(re.findall(r"'(\w+)'", privilege_list)) <= {
            "SELECT",
            "INSERT",
            "UPDATE",
            "DELETE",
        }
    assert not re.search(r"\bGRANT (ALL|TRUNCATE|REFERENCES|TRIGGER)\b", upgrade_sql)


def test_reader_role_keeps_exactly_its_table_list(upgrade_sql) -> None:
    granted: set[str] = set()
    for creator in READER_CREATORS:
        sql = offline_sql(_load(VERSIONS / f"{creator}.py"))
        for block in re.findall(
            rf"GRANT SELECT ON(?: TABLE)? ([^;]*?)\s+TO {READER}", sql, re.S
        ):
            granted.update(re.findall(r"research\.(\w+)", block))
    assert granted == set(EXPECTED["reader"]) | set(EXPECTED["writer"][:7])
    # The other creators never granted the reader anything.
    for creator in (
        "20261130_hk7543_auction_obs",
        "20261124_hk6148_futures_minutes",
        "20261129_hk7360_us_pfwd",
        "20261129_hk7406_tradingview_alerts",
        "20261126_hk6757_kr_auction_revisions",
    ):
        assert READER not in offline_sql(_load(VERSIONS / f"{creator}.py"))
    # And this migration adds no table to that list: it grants nothing by name.
    assert READER not in upgrade_sql


def test_no_percent_so_the_offline_render_is_the_text_that_runs(upgrade_sql) -> None:
    assert "%" not in upgrade_sql


def test_downgrade_drops_views_then_moves_tables_back(downgrade_sql) -> None:
    drops = re.findall(r"DROP VIEW research\.(\w+);", downgrade_sql)
    moves = re.findall(r"ALTER TABLE public\.(\w+) SET SCHEMA research;", downgrade_sql)
    assert sorted(drops) == sorted(set(ALL) - MODULE.BRIDGED)
    assert sorted(moves) == sorted(ALL)
    assert downgrade_sql.rindex("DROP VIEW") < downgrade_sql.index(
        "SET SCHEMA research"
    )
    # The bridged compat table is dropped by name, not as a view.
    assert "DROP TABLE research.tradingview_alerts" in downgrade_sql
    assert (
        "DROP FUNCTION research.bridge_tradingview_alerts_to_public()" in downgrade_sql
    )
    assert "is not the compatibility view" in downgrade_sql


def test_preflight_refuses_a_half_moved_layout(upgrade_sql) -> None:
    assert "is not a table" in upgrade_sql
    assert "already exists" in upgrade_sql
    assert "A function body still references a moved research table" in upgrade_sql


def test_expand_contract_marker_is_present() -> None:
    assert "# expand-contract: contract-step 8716" in (
        VERSIONS / f"{REVISION}.py"
    ).read_text(encoding="utf-8")
