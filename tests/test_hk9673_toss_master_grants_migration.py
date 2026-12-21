"""Offline contract for Fillwire Toss symbol master grants (hk 9673)."""

import re
from types import SimpleNamespace

from alembic.script import ScriptDirectory

from scripts.export_market_data_schema import ROOT, offline_sql

REVISION = "20261222_hk9673_toss_master"
PARENT = "20261222_hk9670_benzinga"
WRITER = "at_marketdata_writer"
LOGIN = "fillwire_marketdata_login"
VALUATION_TABLE = "public.market_valuation_snapshots"
VALUATION_SEQUENCE = "public.market_valuation_snapshots_id_seq"
DELETE_FUNCTION = "public.reject_non_toss_market_valuation_delete"
DELETE_TRIGGER = "trg_market_valuation_writer_toss_delete_guard"

KR_UPDATE_COLUMNS = (
    "security_type",
    "is_common_share",
    "listing_status",
    "list_date",
    "delist_date",
    "shares_outstanding",
    "leverage_factor",
    "krx_trading_suspended",
    "nxt_trading_suspended",
    "isin",
    "toss_master_updated_at",
)
US_UPDATE_COLUMNS = (
    "security_type",
    "is_common_share",
    "listing_status",
    "list_date",
    "delist_date",
    "shares_outstanding",
    "leverage_factor",
    "isin",
    "toss_master_updated_at",
    "is_common_stock",
)
VALUATION_SELECT_COLUMNS = (
    "id",
    "market",
    "symbol",
    "snapshot_date",
    "source",
    "market_cap",
    "raw_payload",
)
VALUATION_INSERT_COLUMNS = (
    "market",
    "symbol",
    "snapshot_date",
    "source",
    "market_cap",
    "raw_payload",
)
VALUATION_UPDATE_COLUMNS = (
    "market_cap",
    "raw_payload",
    "computed_at",
    "updated_at",
)


def _migration():
    return ScriptDirectory(str(ROOT / "alembic")).get_revision(REVISION).module


def _downgrade_sql(migration) -> str:
    return offline_sql(SimpleNamespace(upgrade=migration.downgrade))


def _privileges(sql: str, verb: str) -> list[str]:
    direction = "TO" if verb == "GRANT" else "FROM"
    return re.findall(rf"{verb} (.+?) {direction} {WRITER};", sql)


def _column_grant(sql: str, privilege: str, table: str) -> set[str]:
    matches = re.findall(
        rf"GRANT {privilege} \(([^)]+)\) ON TABLE public\.{table} TO {WRITER};",
        sql,
    )
    assert len(matches) == 1
    return set(matches[0].split(", "))


def _function_body(sql: str) -> str:
    return (
        sql.split(f"CREATE FUNCTION {DELETE_FUNCTION}()", 1)[1]
        .split("AS $$", 1)[1]
        .split("$$;", 1)[0]
    )


def _expected_grants() -> list[str]:
    return [
        f"UPDATE ({', '.join(KR_UPDATE_COLUMNS)}) ON TABLE public.kr_symbol_universe",
        f"UPDATE ({', '.join(US_UPDATE_COLUMNS)}) ON TABLE public.us_symbol_universe",
        f"SELECT ({', '.join(VALUATION_SELECT_COLUMNS)}) ON TABLE {VALUATION_TABLE}",
        f"INSERT ({', '.join(VALUATION_INSERT_COLUMNS)}) ON TABLE {VALUATION_TABLE}",
        f"UPDATE ({', '.join(VALUATION_UPDATE_COLUMNS)}) ON TABLE {VALUATION_TABLE}",
        f"DELETE ON TABLE {VALUATION_TABLE}",
        f"USAGE ON SEQUENCE {VALUATION_SEQUENCE}",
    ]


def test_revision_is_in_single_head_ancestry_and_test_is_sharded() -> None:
    directory = ScriptDirectory(str(ROOT / "alembic"))
    heads = directory.get_heads()
    assert len(heads) == 1
    assert REVISION in {
        revision.revision for revision in directory.iterate_revisions(heads[0], "base")
    }
    assert directory.get_revision(REVISION).down_revision == PARENT
    assert len(REVISION) <= 32

    test_file = "tests/test_hk9673_toss_master_grants_migration.py"
    assignments = [
        path
        for path in (ROOT / "ci_shards").glob("shard-*.txt")
        if test_file in path.read_text(encoding="utf-8").splitlines()
    ]
    assert len(assignments) == 1


def test_upgrade_grants_exact_missing_pr169_privileges_and_downgrade_reverses() -> None:
    migration = _migration()
    upgrade = offline_sql(migration)
    downgrade = _downgrade_sql(migration)
    expected = _expected_grants()

    assert _privileges(upgrade, "GRANT") == expected
    assert _privileges(downgrade, "REVOKE") == expected
    assert not _privileges(downgrade, "GRANT")
    assert "TRUNCATE" not in upgrade + downgrade
    assert not re.search(
        r"GRANT SELECT \([^)]*\) ON TABLE public\.(?:kr|us)_symbol_universe",
        upgrade,
    )
    assert "updated_at" not in _column_grant(
        upgrade, "UPDATE", "kr_symbol_universe"
    )
    assert "updated_at" not in _column_grant(
        upgrade, "UPDATE", "us_symbol_universe"
    )


def test_listed_update_columns_are_granted_and_unlisted_columns_are_not() -> None:
    upgrade = offline_sql(_migration())

    kr_updates = _column_grant(upgrade, "UPDATE", "kr_symbol_universe")
    us_updates = _column_grant(upgrade, "UPDATE", "us_symbol_universe")
    valuation_updates = _column_grant(
        upgrade, "UPDATE", "market_valuation_snapshots"
    )
    assert "security_type" in kr_updates
    assert "is_common_stock" in us_updates
    assert "market_cap" in valuation_updates
    assert "sector_id" not in kr_updates
    assert "sector_id" not in us_updates
    assert "per" not in valuation_updates
    assert kr_updates == set(KR_UPDATE_COLUMNS)
    assert us_updates == set(US_UPDATE_COLUMNS)
    assert valuation_updates == set(VALUATION_UPDATE_COLUMNS)


def test_writer_delete_guard_allows_toss_openapi_and_refuses_other_sources() -> None:
    body = _function_body(offline_sql(_migration()))

    assert re.search(
        r"SELECT pg_catalog\.pg_has_role\(current_user, writer\.oid, 'member'\)\s+"
        r"AND NOT active_role\.rolsuper\s+INTO writer_member\s+"
        r"FROM pg_catalog\.pg_roles AS writer\s+"
        r"JOIN pg_catalog\.pg_roles AS active_role\s+"
        r"ON active_role\.rolname = current_user\s+"
        r"WHERE writer\.rolname = 'at_marketdata_writer'",
        body,
    )
    assert re.search(
        r"IF COALESCE\(writer_member, false\) AND "
        r"OLD\.source <> 'toss_openapi' THEN\s+"
        r"RAISE EXCEPTION 'at_marketdata_writer may delete only toss_openapi "
        r"valuation rows';",
        body,
    )
    assert body.count("RAISE EXCEPTION") == 1
    assert "RETURN OLD;" in body


def test_delete_guard_is_installed_before_grant_and_removed_after_revoke() -> None:
    migration = _migration()
    upgrade = offline_sql(migration)
    downgrade = _downgrade_sql(migration)

    assert re.search(
        rf"CREATE TRIGGER {DELETE_TRIGGER}\s+BEFORE DELETE ON {VALUATION_TABLE}\s+"
        rf"FOR EACH ROW\s+EXECUTE FUNCTION {re.escape(DELETE_FUNCTION)}\(\);",
        upgrade,
    )
    assert upgrade.index(f"CREATE TRIGGER {DELETE_TRIGGER}") < upgrade.index(
        "GRANT DELETE"
    )
    assert (
        downgrade.index("REVOKE DELETE")
        < downgrade.index(f"DROP TRIGGER {DELETE_TRIGGER} ON {VALUATION_TABLE}")
        < downgrade.index(f"DROP FUNCTION {DELETE_FUNCTION}()")
    )


def test_grants_are_conditional_on_writer_roles_and_objects() -> None:
    upgrade = offline_sql(_migration())

    assert f"rolname = '{WRITER}'" in upgrade
    assert f"rolname = '{LOGIN}'" in upgrade
    assert (
        "Market-data grants skipped: writer grant group or login is absent" in upgrade
    )
    for name in (
        "public.kr_symbol_universe",
        "public.us_symbol_universe",
        VALUATION_TABLE,
        VALUATION_SEQUENCE,
    ):
        assert f"pg_catalog.to_regclass('{name}') IS NOT NULL THEN" in upgrade
        assert f"Missing market-data writer grant object {name}" in upgrade
    assert "ELSIF current_user = 'at_migration_owner'" in upgrade


def test_every_listed_column_exists_on_the_at_models() -> None:
    from app.models.kr_symbol_universe import KRSymbolUniverse
    from app.models.market_valuation_snapshot import MarketValuationSnapshot
    from app.models.us_symbol_universe import USSymbolUniverse

    required = {
        "public.kr_symbol_universe": (
            KRSymbolUniverse.__table__,
            set(KR_UPDATE_COLUMNS),
        ),
        "public.us_symbol_universe": (
            USSymbolUniverse.__table__,
            set(US_UPDATE_COLUMNS),
        ),
        VALUATION_TABLE: (
            MarketValuationSnapshot.__table__,
            set(VALUATION_SELECT_COLUMNS)
            | set(VALUATION_INSERT_COLUMNS)
            | set(VALUATION_UPDATE_COLUMNS),
        ),
    }
    missing = {
        table: sorted(columns - set(model.columns.keys()))
        for table, (model, columns) in required.items()
    }
    assert {table: columns for table, columns in missing.items() if columns} == {}


def test_writer_contract_records_the_toss_master_boundary() -> None:
    contract = (ROOT / "docs/contracts/market-data-writer.md").read_text(
        encoding="utf-8"
    )

    assert REVISION in contract
    assert "toss_openapi" in contract
    assert DELETE_TRIGGER in contract
