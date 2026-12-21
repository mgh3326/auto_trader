"""Offline contract for the Fillwire Toss symbol master writer grants (hk 9673).

The writer-role DELETE/UPDATE round trip runs in CI (tests/ci/check_minute_storage.py).
"""

import re
from types import SimpleNamespace

from alembic.script import ScriptDirectory

from scripts.export_market_data_schema import ROOT, offline_sql

REVISION = "20261222_hk9673_toss_master"
PREVIOUS = "20261222_hk9670_benzinga"
WRITER = "at_marketdata_writer"
LOGIN = "fillwire_marketdata_login"
VALUATIONS = "public.market_valuation_snapshots"
# Fillwire PR #169 privilege table minus what hk 9631 already granted.
KR_UPDATE = {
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
}
US_UPDATE = {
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
}
VALUATION_SELECT = {
    "id",
    "market",
    "symbol",
    "snapshot_date",
    "source",
    "market_cap",
    "raw_payload",
}
VALUATION_INSERT = {
    "market",
    "symbol",
    "snapshot_date",
    "source",
    "market_cap",
    "raw_payload",
}
VALUATION_UPDATE = {"market_cap", "raw_payload", "computed_at", "updated_at"}
FUNCTION = "public.reject_non_toss_market_valuation_delete()"
TRIGGER = "trg_market_valuation_writer_toss_delete_guard"
WRITE_FUNCTION = "public.reject_non_toss_market_valuation_write"
WRITE_TRIGGER = "trg_market_valuation_writer_toss_write_guard"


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
    test_file = "tests/test_hk9673_toss_master_grants_migration.py"
    assignments = [
        path
        for path in (ROOT / "ci_shards").glob("shard-*.txt")
        if test_file in path.read_text(encoding="utf-8").splitlines()
    ]
    assert len(assignments) == 1


def test_upgrade_grants_exactly_the_pr169_columns() -> None:
    upgrade = offline_sql(_migration())
    assert (
        _columns(upgrade, "GRANT", "UPDATE", "public.kr_symbol_universe") == KR_UPDATE
    )
    assert (
        _columns(upgrade, "GRANT", "UPDATE", "public.us_symbol_universe") == US_UPDATE
    )
    assert _columns(upgrade, "GRANT", "SELECT", VALUATIONS) == VALUATION_SELECT
    assert _columns(upgrade, "GRANT", "INSERT", VALUATIONS) == VALUATION_INSERT
    assert _columns(upgrade, "GRANT", "UPDATE", VALUATIONS) == VALUATION_UPDATE
    assert f"GRANT DELETE ON TABLE {VALUATIONS} TO {WRITER};" in upgrade
    assert f"GRANT USAGE ON SEQUENCE {VALUATIONS}_id_seq TO {WRITER};" in upgrade
    assert not re.search(r"GRANT (?:ALL|TRUNCATE)\b", upgrade)
    # No table-wide UPDATE/INSERT/SELECT and no DELETE on the universe tables.
    assert not re.search(r"GRANT (?:UPDATE|INSERT|SELECT) ON TABLE", upgrade)
    assert "DELETE ON TABLE public.kr_symbol_universe" not in upgrade
    assert "DELETE ON TABLE public.us_symbol_universe" not in upgrade


def test_granted_columns_are_new_and_exist_on_the_models() -> None:
    from app.models.kr_symbol_universe import KRSymbolUniverse
    from app.models.market_valuation_snapshot import MarketValuationSnapshot
    from app.models.us_symbol_universe import USSymbolUniverse

    kr = set(KRSymbolUniverse.__table__.columns.keys())
    us = set(USSymbolUniverse.__table__.columns.keys())
    valuation = set(MarketValuationSnapshot.__table__.columns.keys())
    assert KR_UPDATE <= kr
    assert US_UPDATE <= us
    assert VALUATION_SELECT | VALUATION_INSERT | VALUATION_UPDATE <= valuation

    # hk 9631 owns SELECT on every universe column and the small UPDATE sets.
    hk9631 = _prior_grants("20261221_hk9631_writer_grants")
    for table in ("kr_symbol_universe", "us_symbol_universe"):
        already = _columns(hk9631, "GRANT", "UPDATE", f"public.{table}")
        assert not already & (KR_UPDATE if table.startswith("kr") else US_UPDATE)
    assert not re.search(r"market_valuation_snapshots", hk9631)


def test_downgrade_revokes_exactly_the_upgrade_grants() -> None:
    upgrade = offline_sql(_migration())
    downgrade = _downgrade_sql()
    grants = re.findall(rf"GRANT (.+?) TO {WRITER};", upgrade)
    revokes = re.findall(rf"REVOKE (.+?) FROM {WRITER};", downgrade)
    assert revokes == grants
    assert not re.search(rf"GRANT .+? TO {WRITER};", downgrade)
    assert (
        downgrade.index("REVOKE DELETE")
        < downgrade.index(f"DROP TRIGGER {TRIGGER} ON {VALUATIONS}")
        < downgrade.index(f"DROP FUNCTION {FUNCTION}")
    )


def test_delete_guard_is_installed_before_the_delete_grant() -> None:
    upgrade = offline_sql(_migration())
    body = upgrade.split(f"CREATE FUNCTION {FUNCTION.removesuffix('()')}()", 1)[1]
    body = body.split("$$;", 2)[0]
    assert re.search(
        r"pg_catalog\.pg_has_role\(current_user, writer\.oid, 'member'\)\s+"
        r"AND NOT active_role\.rolsuper",
        body,
    )
    assert "writer.rolname = 'at_marketdata_writer'" in body
    assert "OLD.source <> 'toss_openapi'" in body
    assert "RETURN OLD;" in body
    assert re.search(
        rf"CREATE TRIGGER {TRIGGER}\s+BEFORE DELETE ON {re.escape(VALUATIONS)}\s+"
        r"FOR EACH ROW\s+EXECUTE FUNCTION "
        rf"{re.escape(FUNCTION.removesuffix('()'))}\(\);",
        upgrade,
    )
    assert upgrade.index(f"CREATE TRIGGER {TRIGGER}") < upgrade.index("GRANT DELETE")


def test_grants_require_group_and_login_and_every_object() -> None:
    upgrade = offline_sql(_migration())
    downgrade = _downgrade_sql()
    assert f"rolname = '{WRITER}'" in upgrade
    assert f"rolname = '{LOGIN}'" in upgrade
    assert (
        "Market-data grants skipped: writer grant group or login is absent" in upgrade
    )
    assert f"rolname = '{WRITER}'" in downgrade
    for name in (
        "public.kr_symbol_universe",
        "public.us_symbol_universe",
        VALUATIONS,
        f"{VALUATIONS}_id_seq",
    ):
        assert f"pg_catalog.to_regclass('{name}') IS NOT NULL THEN" in upgrade
    assert "ELSIF current_user = 'at_migration_owner'" in upgrade


def test_contract_names_the_grants_and_ci_exercises_the_guard() -> None:
    contract = (ROOT / "docs/contracts/market-data-writer.md").read_text(
        encoding="utf-8"
    )
    assert "hk 9673" in contract
    assert "toss_openapi" in contract
    ci = (ROOT / "tests/ci/check_minute_storage.py").read_text(encoding="utf-8")
    assert f'TOSS_MASTER_REVISION = "{REVISION}"' in ci
    assert "may delete only toss_openapi valuation rows" in ci


def test_write_guard_limits_writer_insert_and_update_to_toss_rows() -> None:
    upgrade = offline_sql(_migration())
    downgrade = _downgrade_sql()
    body = upgrade.split(f"CREATE FUNCTION {WRITE_FUNCTION}()", 1)[1].split("$$;", 2)[0]
    assert re.search(
        r"pg_catalog\.pg_has_role\(current_user, writer\.oid, 'member'\)\s+"
        r"AND NOT active_role\.rolsuper",
        body,
    )
    assert "NEW.source <> 'toss_openapi'" in body
    assert "TG_OP = 'UPDATE' AND OLD.source <> 'toss_openapi'" in body
    assert "RETURN NEW;" in body
    assert re.search(
        rf"CREATE TRIGGER {WRITE_TRIGGER}\s+BEFORE INSERT OR UPDATE ON "
        rf"{re.escape(VALUATIONS)}\s+FOR EACH ROW\s+EXECUTE FUNCTION "
        rf"{re.escape(WRITE_FUNCTION)}\(\);",
        upgrade,
    )
    first_grant = upgrade.index("GRANT UPDATE (market_cap")
    assert upgrade.index(f"CREATE TRIGGER {WRITE_TRIGGER}") < first_grant
    assert (
        downgrade.index("REVOKE DELETE")
        < downgrade.index(f"DROP TRIGGER {WRITE_TRIGGER} ON {VALUATIONS}")
        < downgrade.index(f"DROP FUNCTION {WRITE_FUNCTION}()")
    )
