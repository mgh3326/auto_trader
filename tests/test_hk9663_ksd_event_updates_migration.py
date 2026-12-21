"""Offline contract for Fillwire KIS KSD event updates and value replacement."""

import re
from types import SimpleNamespace

from alembic.script import ScriptDirectory

from scripts.export_market_data_schema import ROOT, offline_sql

REVISION = "20261222_hk9663_ksd_updates"
PARENT = "20261222_hk9658_mover_grants"
DAILY_REVISION = "20261221_hk9648_event_updates"
NOTICE_REVISION = "20261221_hk9607_notice_grants"
VALUES_REVISION = "20261221_hk9645_writer_grants"

# Fillwire PR #166.
EVENT_COLUMNS = set(
    """
    country currency symbol company_name title event_date source_timezone
    time_hint status raw_payload_json fetched_at updated_at
    """.split()
)
VALUE_COLUMNS = {"actual", "forecast", "unit", "value_details", "updated_at"}


def _function_body(sql: str) -> str:
    return sql.split("AS $$", 1)[1].split("$$;", 1)[0]


def _update_columns(sql: str, table: str) -> set[str]:
    matches = re.findall(
        rf"GRANT UPDATE \(([^)]+)\) ON TABLE public\.{table} TO at_marketdata_writer;",
        sql,
    )
    return {column for match in matches for column in match.split(", ")}


def test_ksd_grant_and_downgrade() -> None:
    directory = ScriptDirectory(str(ROOT / "alembic"))
    head = directory.get_current_head()
    assert head is not None
    assert REVISION in {
        revision.revision for revision in directory.iterate_revisions(head, "base")
    }
    revision = directory.get_revision(REVISION)
    assert revision.down_revision == PARENT
    migration = revision.module
    upgrade = offline_sql(migration)
    downgrade = offline_sql(SimpleNamespace(upgrade=migration.downgrade))
    daily = offline_sql(directory.get_revision(DAILY_REVISION).module)
    notice = offline_sql(directory.get_revision(NOTICE_REVISION).module)
    values = offline_sql(directory.get_revision(VALUES_REVISION).module)

    assert (
        _update_columns(upgrade, "market_events")
        == EVENT_COLUMNS - (_update_columns(daily + notice, "market_events"))
        == {"currency"}
    )
    assert VALUE_COLUMNS <= _update_columns(values, "market_event_values")
    assert re.findall(r"\bGRANT (.+?);", upgrade) == [
        "UPDATE (currency) ON TABLE public.market_events TO at_marketdata_writer",
        "DELETE ON TABLE public.market_event_values TO at_marketdata_writer",
    ]
    assert re.findall(r"\bREVOKE (.+?);", downgrade) == [
        "UPDATE (currency) ON TABLE public.market_events FROM at_marketdata_writer",
        "DELETE ON TABLE public.market_event_values FROM at_marketdata_writer",
    ]
    for sql in (upgrade, downgrade):
        assert (
            "IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'at_marketdata_writer')"
            in sql
        )
    assert "ELSE RAISE WARNING" in upgrade
    assert "TRUNCATE" not in upgrade + downgrade
    assert _function_body(downgrade).split() == _function_body(daily).split()


def test_ksd_guard_preserves_hk9648_rules() -> None:
    directory = ScriptDirectory(str(ROOT / "alembic"))
    previous = _function_body(
        offline_sql(directory.get_revision(DAILY_REVISION).module)
    )
    body = _function_body(offline_sql(directory.get_revision(REVISION).module))

    assert (
        "OLD.source NOT IN ('upbit_notice', 'bithumb_notice', 'dart', 'finnhub', 'kis_ksd')"
        in body
    )
    ksd_case = re.search(
        r"WHEN OLD.source IN \('kis_ksd'\) THEN ARRAY\[([^]]+)\]", body
    )
    assert ksd_case is not None
    assert set(re.findall(r"'([^']+)'", ksd_case[1])) == EVENT_COLUMNS
    preserved = (
        body.replace(ksd_case[0], "", 1)
        .replace(", 'kis_ksd'", "", 1)
        .replace("DART, Finnhub, or KIS KSD rows", "DART, or Finnhub rows", 1)
    )
    assert preserved.split() == previous.split()


def test_ksd_value_delete_guard_is_installed_before_grant_and_removed_after_revoke() -> (
    None
):
    directory = ScriptDirectory(str(ROOT / "alembic"))
    migration = directory.get_revision(REVISION).module
    upgrade = offline_sql(migration)
    downgrade = offline_sql(SimpleNamespace(upgrade=migration.downgrade))
    function = "public.reject_non_ksd_market_event_value_delete()"
    trigger = "trg_market_event_values_writer_ksd_delete_guard"
    body = _function_body(upgrade.split(f"CREATE FUNCTION {function}", 1)[1])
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
        r"IF COALESCE\(writer_member, false\) THEN\s+IF NOT EXISTS \(\s+"
        r"SELECT 1\s+FROM public\.market_events AS event\s+"
        r"WHERE event\.id = OLD\.event_id AND event\.source = 'kis_ksd'\s+"
        r"FOR SHARE\s+\) THEN\s+RAISE EXCEPTION",
        body,
    )
    assert "RETURN OLD;" in body
    assert re.search(
        rf"CREATE TRIGGER {trigger}\s+BEFORE DELETE ON public\.market_event_values\s+"
        rf"FOR EACH ROW\s+EXECUTE FUNCTION {re.escape(function)};",
        upgrade,
    )
    assert upgrade.index(f"CREATE TRIGGER {trigger}") < upgrade.index("GRANT DELETE")
    assert (
        downgrade.index("REVOKE DELETE")
        < downgrade.index(f"DROP TRIGGER {trigger} ON public.market_event_values")
        < downgrade.index(f"DROP FUNCTION {function}")
    )
