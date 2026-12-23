"""Offline contract for hk 9911: superusers are exempt from the writer update guard."""

import re
from types import SimpleNamespace

from alembic.script import ScriptDirectory

from scripts.export_market_data_schema import ROOT, offline_sql

REVISION = "20261223_hk9911_writer_guard"
PARENT = "20261222_hk9679_fnguide_grants"
HK9670 = "20261222_hk9670_benzinga"
FUNCTION = "public.reject_non_notice_market_event_update()"
EXEMPT = (
    "SELECT pg_catalog.pg_has_role(current_user, writer.oid, 'member') "
    "AND NOT active_role.rolsuper INTO writer_member FROM pg_catalog.pg_roles AS writer "
    "JOIN pg_catalog.pg_roles AS active_role ON active_role.rolname = current_user "
    "WHERE writer.rolname = 'at_marketdata_writer';"
)
# Tokens of the hk 9670 membership test (the body downgrade restores).
PLAIN = (
    "SELECT pg_catalog.pg_has_role(current_user, oid, 'member') INTO writer_member "
    "FROM pg_catalog.pg_roles WHERE rolname = 'at_marketdata_writer';"
)


def _function_body(sql: str) -> str:
    # Locate the update guard by name: hk 9670 also renders a value-delete function.
    after_name = sql.split(f"FUNCTION {FUNCTION}", 1)[1]
    return after_name.split("AS $$", 1)[1].split("$$;", 1)[0]


def _tokens(text: str) -> str:
    return " ".join(text.split())


def _render():
    directory = ScriptDirectory(str(ROOT / "alembic"))
    migration = directory.get_revision(REVISION).module
    upgrade = offline_sql(migration)
    downgrade = offline_sql(SimpleNamespace(upgrade=migration.downgrade))
    parent = offline_sql(directory.get_revision(HK9670).module)
    return directory, upgrade, downgrade, parent


def test_revision_is_the_single_head_on_top_of_hk9679() -> None:
    directory = ScriptDirectory(str(ROOT / "alembic"))
    assert directory.get_current_head() == REVISION
    assert directory.get_revision(REVISION).down_revision == PARENT
    assert len(REVISION) <= 32


def test_only_the_function_is_replaced_in_both_directions() -> None:
    _, upgrade, downgrade, _ = _render()
    for sql in (upgrade, downgrade):
        assert sql.count("CREATE OR REPLACE FUNCTION") == 1
        assert "GRANT" not in sql and "REVOKE" not in sql
        assert not re.search(r"\b(?:CREATE|DROP|ALTER) TRIGGER\b|\bTRUNCATE\b", sql)
        assert FUNCTION in sql


def test_upgrade_body_exempts_superusers_and_matches_hk9670_otherwise() -> None:
    _, upgrade, _, parent = _render()
    body = _function_body(upgrade)
    assert body.count("NOT active_role.rolsuper") == 1
    assert _tokens(EXEMPT) in _tokens(body)
    # Apart from the membership test, the body is the hk 9670 body token for token.
    assert _tokens(body).replace(_tokens(EXEMPT), _tokens(PLAIN)) == _tokens(
        _function_body(parent)
    )


def test_downgrade_body_restores_hk9670_body() -> None:
    _, _, downgrade, parent = _render()
    assert _tokens(_function_body(downgrade)) == _tokens(_function_body(parent))
    assert "NOT active_role.rolsuper" not in _function_body(downgrade)


def test_source_list_and_messages_are_unchanged() -> None:
    _, upgrade, _, parent = _render()
    body = _function_body(upgrade)
    assert (
        "OLD.source NOT IN ('upbit_notice', 'bithumb_notice', 'dart', 'finnhub', "
        "'kis_ksd', 'benzinga')"
    ) in body
    for message in (
        "at_marketdata_writer may update only crypto notice, DART, Finnhub, "
        "KIS KSD, or Benzinga rows",
        "at_marketdata_writer update changes a column outside the source allowlist",
    ):
        assert message in body
        assert message in _function_body(parent)
