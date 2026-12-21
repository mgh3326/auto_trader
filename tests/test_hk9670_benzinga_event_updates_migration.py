"""Offline contract for Fillwire Benzinga event updates and value replacement."""

import re
from types import SimpleNamespace

from alembic.script import ScriptDirectory

from scripts.export_market_data_schema import ROOT, offline_sql

REVISION = "20261222_hk9670_benzinga"
PARENT = "20261222_hk9663_ksd_updates"
EARLIER_UPDATE_REVISIONS = (
    "20261221_hk9607_notice_grants",
    "20261221_hk9648_event_updates",
    PARENT,
)

# Fillwire PR #168, public.market_events UPDATE columns.
EVENT_COLUMNS = set(
    """
    country event_date symbol symbols company_name title currency source_url status
    source_timezone time_hint importance fiscal_year fiscal_quarter
    provider_created_at provider_created_raw provider_updated_at
    provider_updated_raw fetched_at raw_payload_json release_time_utc
    release_time_local published_date published_precision published_at
    published_offset updated_at
    """.split()
)


def _function_body(sql: str, name: str) -> str:
    return (
        sql.split(f"FUNCTION public.{name}()", 1)[1]
        .split("AS $$", 1)[1]
        .split("$$;", 1)[0]
    )


def _update_guard(sql: str) -> str:
    return _function_body(sql, "reject_non_notice_market_event_update")


def _delete_guard(sql: str) -> str:
    return _function_body(sql, "reject_non_ksd_market_event_value_delete")


def _update_columns(sql: str) -> set[str]:
    matches = re.findall(
        r"GRANT UPDATE \(([^)]+)\) ON TABLE public\.market_events TO at_marketdata_writer;",
        sql,
    )
    return {column for match in matches for column in match.split(", ")}


def _render():
    directory = ScriptDirectory(str(ROOT / "alembic"))
    migration = directory.get_revision(REVISION).module
    upgrade = offline_sql(migration)
    downgrade = offline_sql(SimpleNamespace(upgrade=migration.downgrade))
    earlier = [
        offline_sql(directory.get_revision(revision).module)
        for revision in EARLIER_UPDATE_REVISIONS
    ]
    return directory, upgrade, downgrade, earlier


def test_benzinga_grants_only_missing_update_columns() -> None:
    directory, upgrade, downgrade, earlier = _render()
    head = directory.get_current_head()
    assert head is not None
    assert REVISION in {
        revision.revision for revision in directory.iterate_revisions(head, "base")
    }
    assert directory.get_revision(REVISION).down_revision == PARENT

    missing = EVENT_COLUMNS - _update_columns("".join(earlier))
    assert missing == {"fiscal_quarter", "fiscal_year", "symbols"}
    grant = (
        "UPDATE (fiscal_quarter, fiscal_year, symbols) ON TABLE public.market_events"
    )
    assert re.findall(r"\bGRANT (.+?);", upgrade) == [
        f"{grant} TO at_marketdata_writer"
    ]
    assert re.findall(r"\bREVOKE (.+?);", downgrade) == [
        f"{grant} FROM at_marketdata_writer"
    ]
    for sql in (upgrade, downgrade):
        assert (
            "IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'at_marketdata_writer')"
            in sql
        )
        # The triggers installed by hk 9607 and hk 9663 stay as they are.
        assert not re.search(r"\b(?:CREATE|DROP|ALTER) TRIGGER\b|\bTRUNCATE\b", sql)
    assert "ELSE RAISE WARNING" in upgrade


def test_update_guard_adds_benzinga_and_keeps_other_sources() -> None:
    _, upgrade, downgrade, earlier = _render()
    previous = _update_guard(earlier[-1])
    body = _update_guard(upgrade)

    # Shape consumed by fillwire@ace6630 guardSupportsAdditionalSource.
    assert body.count("OLD.source NOT IN") == 1
    assert re.search(
        r"IF COALESCE\(writer_member, false\)\s+AND \(\s+"
        r"OLD.source NOT IN \('upbit_notice', 'bithumb_notice', 'dart', 'finnhub', "
        r"'kis_ksd', 'benzinga'\)\s+"
        r"OR NEW.source IS DISTINCT FROM OLD.source\s+\) THEN\s+RAISE EXCEPTION",
        body,
    )
    case = re.search(r"WHEN OLD.source IN \('benzinga'\) THEN ARRAY\[([^]]+)\]", body)
    assert case is not None
    assert set(re.findall(r"'([^']+)'", case[1])) == EVENT_COLUMNS
    preserved = (
        body.replace(case[0], "", 1)
        .replace(", 'benzinga'", "", 1)
        .replace("KIS KSD, or Benzinga rows", "or KIS KSD rows", 1)
    )
    assert preserved.split() == previous.split()
    assert _update_guard(downgrade).split() == previous.split()


def test_value_delete_guard_adds_only_benzinga() -> None:
    _, upgrade, downgrade, earlier = _render()
    previous = _delete_guard(earlier[-1])
    body = _delete_guard(upgrade)

    assert "event.source IN ('kis_ksd', 'benzinga')" in body
    preserved = body.replace(
        "event.source IN ('kis_ksd', 'benzinga')", "event.source = 'kis_ksd'", 1
    ).replace("KIS KSD or Benzinga event values", "KIS KSD event values", 1)
    assert preserved.split() == previous.split()
    assert _delete_guard(downgrade).split() == previous.split()
