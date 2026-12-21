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
    assert head is not None
    assert REVISION in {
        revision.revision for revision in directory.iterate_revisions(head, "base")
    }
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


def test_grant_is_enclosed_by_role_and_table_guards() -> None:
    upgrade = offline_sql(_migration())
    grant = re.search(
        rf"GRANT SELECT \({', '.join(COLUMNS)}\) ON TABLE {TABLE} TO {WRITER};",
        upgrade,
    )
    assert grant is not None
    role_guard = upgrade.index(f"rolname = '{WRITER}'")
    login_guard = upgrade.index("rolname = 'fillwire_marketdata_login'")
    table_guard = upgrade.index(f"pg_catalog.to_regclass('{TABLE}') IS NOT NULL THEN")
    warning = upgrade.index(
        "Market-data grants skipped: writer grant group or login is absent"
    )
    # The GRANT sits inside the table guard, which sits inside the role and
    # login guard; the warning is the ELSE of the outer role/login check.
    assert role_guard < login_guard < table_guard < grant.start() < warning
    assert upgrade.index("ELSIF current_user", table_guard) > grant.end()
    assert upgrade.rindex("END IF;") > warning


def test_predecessor_migrations_never_grant_writer_select_on_breadth() -> None:
    directory = ScriptDirectory(str(ROOT / "alembic"))
    for revision in (
        "20261221_hk9645_writer_grants",
        "20261221_hk9631_writer_grants",
    ):
        sql = offline_sql(directory.get_revision(revision).module)
        assert not re.search(
            rf"GRANT SELECT \([^)]*\) ON TABLE {TABLE} TO {WRITER};", sql
        ), revision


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
