"""Offline contract for the Fillwire DART and Finnhub event UPDATE migration."""

import re
from types import SimpleNamespace

from alembic.script import ScriptDirectory

from scripts.export_market_data_schema import ROOT, offline_sql

REVISION = "20261221_hk9648_event_updates"
PREVIOUS = "20261221_hk9645_writer_grants"
NOTICE_REVISION = "20261221_hk9607_notice_grants"

# Fillwire PR #160, public.market_events UPDATE columns.
DAILY_COLUMNS = {
    "dart": set(
        """
        category market country symbol company_name title event_date published_date
        published_precision published_at published_offset group_key release_time_utc
        release_time_local source_timezone time_hint importance status source_url
        raw_payload_json updated_at
    """.split()
    ),
    "finnhub": set(
        """
        country company_name title release_time_utc release_time_local source_timezone
        time_hint importance status source_url raw_payload_json updated_at
    """.split()
    ),
}


def _function_body(sql: str) -> str:
    return sql.split("AS $$", 1)[1].split("$$;", 1)[0]


def _notice_columns(sql: str) -> set[str]:
    match = re.search(
        r"GRANT UPDATE \(([^)]+)\) ON TABLE public\.market_events TO at_marketdata_writer;",
        sql,
    )
    assert match is not None
    return set(match[1].split(", "))


def test_daily_event_update_grants_and_downgrade() -> None:
    directory = ScriptDirectory(str(ROOT / "alembic"))
    head = directory.get_current_head()
    assert head is not None
    assert REVISION in {
        revision.revision for revision in directory.iterate_revisions(head, "base")
    }
    revision = directory.get_revision(REVISION)
    assert revision.down_revision == PREVIOUS
    migration = revision.module
    upgrade = offline_sql(migration)
    downgrade = offline_sql(SimpleNamespace(upgrade=migration.downgrade))
    previous = offline_sql(directory.get_revision(NOTICE_REVISION).module)

    assert _notice_columns(upgrade) == set.union(
        *DAILY_COLUMNS.values()
    ) - _notice_columns(previous)
    grant = re.findall(r"\bGRANT (.+?);", upgrade)
    assert len(grant) == 1
    assert re.findall(r"\bREVOKE (.+?);", downgrade) == [
        grant[0].replace(" TO ", " FROM ")
    ]
    assert (
        "IF EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = 'at_marketdata_writer')"
        in upgrade
    )
    assert "RAISE WARNING" in upgrade
    assert not re.search(r"\b(?:DELETE|TRUNCATE|TRIGGER)\b", upgrade + downgrade)
    assert _function_body(downgrade).split() == _function_body(previous).split()


def test_rendered_guard_checks_sources_and_per_source_columns() -> None:
    directory = ScriptDirectory(str(ROOT / "alembic"))
    previous = offline_sql(directory.get_revision(NOTICE_REVISION).module)
    body = _function_body(offline_sql(directory.get_revision(REVISION).module))
    assert "pg_catalog.pg_has_role(current_user, oid, 'member')" in body
    # Shape consumed by fillwire@e78cc98 guardSupportsDailyEvents.
    assert body.count("OLD.source NOT IN") == 1
    assert re.search(
        r"IF COALESCE\(writer_member, false\)\s+AND \(\s+"
        r"OLD.source NOT IN \('upbit_notice', 'bithumb_notice', 'dart', 'finnhub'\)\s+"
        r"OR NEW.source IS DISTINCT FROM OLD.source\s+\) THEN\s+RAISE EXCEPTION",
        body,
    )
    arrays = dict(
        re.findall(r"WHEN OLD.source IN \('([^']+)'\) THEN ARRAY\[([^]]+)\]", body)
    )
    assert {
        source: set(re.findall(r"'([^']+)'", columns))
        for source, columns in arrays.items()
    } == DAILY_COLUMNS
    fallback = re.search(r"ELSE ARRAY\[([^]]+)\]", body)
    assert fallback is not None
    assert set(re.findall(r"'([^']+)'", fallback[1])) == _notice_columns(previous)
    assert re.search(
        r"IF \(pg_catalog.to_jsonb\(NEW\) - allowed_columns\)\s+"
        r"IS DISTINCT FROM \(pg_catalog.to_jsonb\(OLD\) - allowed_columns\) THEN\s+RAISE EXCEPTION",
        body,
    )
