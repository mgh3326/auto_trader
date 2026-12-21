"""Offline contract for the breadth slot lookup grant (hk 9652)."""

import re

from alembic.script import ScriptDirectory

from scripts.export_market_data_schema import ROOT, offline_sql

REVISION = "20261222_hk9652_breadth_lookup"
PREVIOUS = "20261221_hk9648_event_updates"
WRITER = "at_marketdata_writer"
TABLE = "public.kr_market_breadth"
COLUMNS = ("market", "trade_date", "observed_at", "source")


def _migration():
    return ScriptDirectory(str(ROOT / "alembic")).get_revision(REVISION).module


def _granted_columns(sql: str) -> list[tuple[str, tuple[str, ...]]]:
    statements = re.findall(rf"GRANT (.+?) TO {WRITER};", sql)
    parsed = []
    for statement in statements:
        match = re.fullmatch(r"SELECT \(([\w, ]+)\) ON TABLE (\S+)", statement)
        assert match is not None, statement
        parsed.append((match.group(2), tuple(match.group(1).split(", "))))
    return parsed


def test_single_head_and_ci_shard() -> None:
    directory = ScriptDirectory(str(ROOT / "alembic"))
    head = directory.get_current_head()
    assert head == REVISION
    assert directory.get_revision(REVISION).down_revision == PREVIOUS
    assert len(REVISION) <= 32
    assignments = [
        path
        for path in (ROOT / "ci_shards").glob("shard-*.txt")
        if "tests/test_hk9652_breadth_lookup_grants_migration.py"
        in path.read_text(encoding="utf-8").splitlines()
    ]
    assert len(assignments) == 1


def test_upgrade_grants_exactly_the_four_lookup_columns() -> None:
    upgrade = offline_sql(_migration())

    assert _granted_columns(upgrade) == [(TABLE, COLUMNS)]


def test_downgrade_revokes_exactly_the_same_grant() -> None:
    migration = _migration()

    class Downgrade:
        upgrade = staticmethod(migration.downgrade)

    downgrade = offline_sql(Downgrade)
    revoked = re.findall(rf"REVOKE (.+?) FROM {WRITER};", downgrade)
    assert [
        re.fullmatch(r"SELECT \(([\w, ]+)\) ON TABLE (\S+)", item).groups()
        for item in revoked
    ] == [(", ".join(COLUMNS), TABLE)]
    assert not re.findall(rf"GRANT (.+?) TO {WRITER};", downgrade)


def test_grant_is_conditional_on_group_login_and_table() -> None:
    upgrade = offline_sql(_migration())

    assert f"rolname = '{WRITER}'" in upgrade
    assert "rolname = 'fillwire_marketdata_login'" in upgrade
    assert (
        "Market-data grants skipped: writer grant group or login is absent" in upgrade
    )
    assert f"pg_catalog.to_regclass('{TABLE}')" in upgrade


def test_no_destructive_trigger_or_function_sql() -> None:
    migration = _migration()

    class Downgrade:
        upgrade = staticmethod(migration.downgrade)

    for sql in (offline_sql(migration), offline_sql(Downgrade)):
        assert not re.search(
            r"\b(?:DELETE|TRUNCATE|TRIGGER|FUNCTION|UPDATE|INSERT)\b", sql
        )


def test_lookup_columns_exist_on_the_breadth_model() -> None:
    from app.models.kr_market_daily import KRMarketBreadth

    columns = set(KRMarketBreadth.__table__.columns.keys())
    assert set(COLUMNS) <= columns
