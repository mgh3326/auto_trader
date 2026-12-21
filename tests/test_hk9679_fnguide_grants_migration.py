"""Offline contract for the Fillwire FnGuide writer grants (hk 9679).

The writer-role INSERT/SELECT round trip and the append-only UPDATE refusal run
in CI (tests/ci/check_minute_storage.py).
"""

import re
from types import SimpleNamespace

from alembic.script import ScriptDirectory

from scripts.export_market_data_schema import ROOT, offline_sql

REVISION = "20261222_hk9679_fnguide_grants"
PREVIOUS = "20261222_hk9673_toss_master"
WRITER = "at_marketdata_writer"
LOGIN = "fillwire_marketdata_login"
TABLES = {
    "public.financial_statement_values",
    "public.financial_statement_confirmations",
    "public.collection_observations",
    "public.consensus_estimates",
    "public.analyst_reports",
}
SELECT_COLUMNS = {
    "public.financial_statement_values": {
        "id",
        "source",
        "symbol",
        "category",
        "account_code",
        "account_name",
        "account_group",
        "qualifier",
        "period_end",
        "period_scope",
        "revision_seq",
        "value",
        "value_reason",
        "unit",
    },
    "public.financial_statement_confirmations": {
        "id",
        "observation_id",
        "value_id",
    },
    "public.collection_observations": {
        "id",
        "source",
        "dataset",
        "page",
        "symbol",
        "observed_date",
    },
    "public.consensus_estimates": {
        "source",
        "symbol",
        "metric",
        "lookback",
        "observed_date",
        "revision_seq",
    },
    "public.analyst_reports": {
        "source",
        "symbol",
        "report_hash",
    },
}
INSERT_COLUMNS = {
    "public.financial_statement_values": {
        "source",
        "market",
        "symbol",
        "category",
        "account_code",
        "account_name",
        "account_group",
        "qualifier",
        "period_end",
        "period_scope",
        "period_label",
        "value",
        "value_reason",
        "unit",
        "digit",
        "line_level",
        "parent_account_code",
        "line_seq",
        "revision_seq",
        "observed_date",
        "first_received_at",
    },
    "public.financial_statement_confirmations": {"observation_id", "value_id"},
    "public.collection_observations": {
        "source",
        "dataset",
        "page",
        "symbol",
        "observed_date",
        "fetched_at",
        "source_url",
        "company_name",
        "status",
        "reason",
        "row_count",
    },
    "public.consensus_estimates": {
        "source",
        "market",
        "symbol",
        "metric",
        "lookback",
        "source_label",
        "value",
        "value_reason",
        "unit",
        "digit",
        "revision_seq",
        "observed_date",
        "first_received_at",
    },
    "public.analyst_reports": {
        "source",
        "symbol",
        "report_hash",
        "report_date",
        "broker",
        "analyst",
        "title",
        "source_report_id",
        "first_received_at",
    },
}
SEQUENCES = {
    f"public.{table}_id_seq"
    for table in (
        "financial_statement_values",
        "financial_statement_confirmations",
        "collection_observations",
        "consensus_estimates",
        "analyst_reports",
    )
}


def _migration():
    return ScriptDirectory(str(ROOT / "alembic")).get_revision(REVISION).module


def _downgrade_sql() -> str:
    return offline_sql(SimpleNamespace(upgrade=_migration().downgrade))


def _columns(sql: str, verb: str, privilege: str, table: str) -> set[str]:
    direction = "TO" if verb == "GRANT" else "FROM"
    matches = re.findall(
        rf"{verb} {privilege} \(([^)]+)\) ON TABLE {re.escape(table)} "
        rf"{direction} {WRITER};",
        sql,
    )
    assert len(matches) == 1, (verb, privilege, table)
    return set(matches[0].split(", "))


def _prior_grants(revision: str) -> str:
    directory = ScriptDirectory(str(ROOT / "alembic"))
    return offline_sql(directory.get_revision(revision).module)


def test_revision_is_in_head_ancestry_and_sharded() -> None:
    directory = ScriptDirectory(str(ROOT / "alembic"))
    head = directory.get_current_head()
    assert head is not None
    assert REVISION in {
        revision.revision for revision in directory.iterate_revisions(head, "base")
    }
    assert directory.get_revision(REVISION).down_revision == PREVIOUS
    assert len(REVISION) <= 32
    test_file = "tests/test_hk9679_fnguide_grants_migration.py"
    assignments = [
        path
        for path in (ROOT / "ci_shards").glob("shard-*.txt")
        if test_file in path.read_text(encoding="utf-8").splitlines()
    ]
    assert len(assignments) == 1


def test_upgrade_grants_exactly_the_pr171_columns() -> None:
    upgrade = offline_sql(_migration())
    for table, expected in SELECT_COLUMNS.items():
        assert _columns(upgrade, "GRANT", "SELECT", table) == expected
    for table, expected in INSERT_COLUMNS.items():
        assert _columns(upgrade, "GRANT", "INSERT", table) == expected
    for sequence in SEQUENCES:
        assert f"GRANT USAGE, SELECT ON SEQUENCE {sequence} TO {WRITER};" in upgrade
    # The append-only hk 8730 tables get no mutation privileges at all.
    assert not re.search(r"GRANT (?:UPDATE|DELETE|TRUNCATE|ALL)\b", upgrade)
    assert not re.search(r"GRANT (?:SELECT|INSERT) ON TABLE", upgrade)
    # hk 9631 already granted the four kr_symbol_universe columns the FnGuide
    # collector reads; this migration must not touch that table.
    assert "kr_symbol_universe" not in upgrade


def test_granted_columns_exist_on_the_models() -> None:
    from app.models.financial_data import (
        AnalystReport,
        CollectionObservation,
        ConsensusEstimate,
        FinancialStatementConfirmation,
        FinancialStatementValue,
    )

    models = {
        "public.financial_statement_values": FinancialStatementValue,
        "public.financial_statement_confirmations": FinancialStatementConfirmation,
        "public.collection_observations": CollectionObservation,
        "public.consensus_estimates": ConsensusEstimate,
        "public.analyst_reports": AnalystReport,
    }
    for table, model in models.items():
        columns = set(model.__table__.columns.keys())
        granted = SELECT_COLUMNS[table] | INSERT_COLUMNS[table]
        assert granted <= columns, (table, granted - columns)
        # The identity column is never an INSERT target; every other column is
        # either granted for write or deliberately left to its default/NULL.
        assert "id" not in INSERT_COLUMNS[table]

    # hk 9631 already covers the universe SELECT the FnGuide collector needs.
    hk9631 = _prior_grants("20261221_hk9631_writer_grants")
    universe = _columns(hk9631, "GRANT", "SELECT", "public.kr_symbol_universe")
    assert {"symbol", "exchange", "security_type", "is_active"} <= universe


def test_downgrade_revokes_exactly_the_upgrade_grants() -> None:
    upgrade = offline_sql(_migration())
    downgrade = _downgrade_sql()
    grants = re.findall(rf"GRANT (.+?) TO {WRITER};", upgrade)
    revokes = re.findall(rf"REVOKE (.+?) FROM {WRITER};", downgrade)
    assert revokes == grants
    assert not re.search(rf"GRANT .+? TO {WRITER};", downgrade)
    for sql in (upgrade, downgrade):
        assert not re.search(r"\b(?:DELETE|TRUNCATE|TRIGGER|FUNCTION)\b", sql)


def test_grants_require_group_and_login_and_every_object() -> None:
    upgrade = offline_sql(_migration())
    downgrade = _downgrade_sql()
    assert f"rolname = '{WRITER}'" in upgrade
    assert f"rolname = '{LOGIN}'" in upgrade
    assert (
        "Market-data grants skipped: writer grant group or login is absent" in upgrade
    )
    assert f"rolname = '{WRITER}'" in downgrade
    for name in (*TABLES, *SEQUENCES):
        assert f"pg_catalog.to_regclass('{name}') IS NOT NULL THEN" in upgrade
    assert "ELSIF current_user = 'at_migration_owner'" in upgrade
