"""Contract tests for Fillwire market-data writer column grants (hk 9631)."""

import re

from alembic.script import ScriptDirectory

from scripts.export_market_data_schema import ROOT, offline_sql

REVISION = "20261221_hk9631_writer_grants"
PREVIOUS = "20261221_hk9626_news_grants"
WRITER = "at_marketdata_writer"
LOGIN = "fillwire_marketdata_login"
TABLES = {
    "public.kr_symbol_trading_flags",
    "public.krx_official_daily",
    "public.krx_official_daily_market_completions",
    "public.kr_symbol_universe",
    "public.us_symbol_universe",
    "public.upbit_symbol_universe",
}
SELECT_COLUMNS = {
    "public.kr_symbol_trading_flags": (
        "symbol",
        "category",
        "state",
        "raw_code",
        "reason_code",
        "effective_date",
        "source",
        "observed_at",
    ),
    "public.krx_official_daily": ("symbol", "session_date"),
    "public.krx_official_daily_market_completions": (
        "session_date",
        "market",
        "first_received_at",
    ),
    "public.kr_symbol_universe": (
        "symbol",
        "name",
        "exchange",
        "nxt_eligible",
        "is_active",
        "sector_id",
        "sector_updated_at",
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
        "created_at",
        "updated_at",
    ),
    "public.us_symbol_universe": (
        "symbol",
        "exchange",
        "name_kr",
        "name_en",
        "is_active",
        "is_common_stock",
        "sector_id",
        "sector_updated_at",
        "security_type",
        "is_common_share",
        "listing_status",
        "list_date",
        "delist_date",
        "shares_outstanding",
        "leverage_factor",
        "isin",
        "toss_master_updated_at",
        "created_at",
        "updated_at",
    ),
    "public.upbit_symbol_universe": (
        "market",
        "quote_currency",
        "base_currency",
        "korean_name",
        "english_name",
        "market_warning",
        "market_event",
        "market_event_observed_at",
        "is_active",
        "created_at",
        "updated_at",
    ),
}
INSERT_COLUMNS = {
    "public.kr_symbol_trading_flags": (
        "symbol",
        "category",
        "state",
        "raw_code",
        "reason_code",
        "effective_date",
        "source",
        "observed_at",
    ),
    "public.krx_official_daily": (
        "symbol",
        "session_date",
        "market",
        "name",
        "open_price",
        "high_price",
        "low_price",
        "close_price",
        "volume",
        "trade_value",
        "market_cap",
        "listed_shares",
        "full_day_zero_volume",
        "field_reasons",
        "source",
        "first_received_at",
    ),
    "public.krx_official_daily_market_completions": (
        "session_date",
        "market",
        "first_received_at",
        "row_count",
        "rejected_count",
    ),
    "public.kr_symbol_universe": (
        "symbol",
        "name",
        "exchange",
        "nxt_eligible",
        "is_active",
        "sector_id",
        "sector_updated_at",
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
    ),
    "public.us_symbol_universe": (
        "symbol",
        "exchange",
        "name_kr",
        "name_en",
        "is_active",
        "is_common_stock",
        "sector_id",
        "sector_updated_at",
        "security_type",
        "is_common_share",
        "listing_status",
        "list_date",
        "delist_date",
        "shares_outstanding",
        "leverage_factor",
        "isin",
        "toss_master_updated_at",
    ),
    "public.upbit_symbol_universe": (
        "market",
        "quote_currency",
        "base_currency",
        "korean_name",
        "english_name",
        "market_warning",
        "market_event",
        "market_event_observed_at",
        "is_active",
    ),
}
UPDATE_COLUMNS = {
    "public.kr_symbol_trading_flags": (
        "state",
        "raw_code",
        "reason_code",
        "effective_date",
        "source",
        "observed_at",
        "updated_at",
    ),
    "public.kr_symbol_universe": (
        "name",
        "exchange",
        "nxt_eligible",
        "is_active",
        "updated_at",
    ),
    "public.us_symbol_universe": (
        "exchange",
        "name_kr",
        "name_en",
        "is_active",
        "updated_at",
    ),
    "public.upbit_symbol_universe": (
        "quote_currency",
        "base_currency",
        "korean_name",
        "english_name",
        "market_warning",
        "market_event",
        "market_event_observed_at",
        "is_active",
        "updated_at",
    ),
}


def _migration():
    directory = ScriptDirectory(str(ROOT / "alembic"))
    return directory.get_revision(REVISION).module


def _offline_sql_downgrade(migration) -> str:
    original = migration.upgrade
    try:
        migration.upgrade = migration.downgrade
        return offline_sql(migration)
    finally:
        migration.upgrade = original


def _grants(sql: str) -> set[str]:
    return set(re.findall(rf"GRANT (.+?) TO {WRITER};", sql))


def _revokes(sql: str) -> set[str]:
    return set(re.findall(rf"REVOKE (.+?) FROM {WRITER};", sql))


def _expected_grants() -> set[str]:
    expected = {
        f"SELECT ({', '.join(columns)}) ON TABLE {table}"
        for table, columns in SELECT_COLUMNS.items()
    }
    expected |= {
        f"INSERT ({', '.join(columns)}) ON TABLE {table}"
        for table, columns in INSERT_COLUMNS.items()
    }
    expected |= {
        f"UPDATE ({', '.join(columns)}) ON TABLE {table}"
        for table, columns in UPDATE_COLUMNS.items()
    }
    return expected


def test_revision_chains_after_hk9626_and_keeps_single_head() -> None:
    directory = ScriptDirectory(str(ROOT / "alembic"))
    migration = directory.get_revision(REVISION)

    assert migration.down_revision == PREVIOUS
    assert migration.revision == REVISION
    assert len(REVISION) <= 32
    assert len(directory.get_heads()) == 1


def test_grants_are_exact_and_downgrade_revokes_the_same_set() -> None:
    migration = _migration()
    upgrade = offline_sql(migration)
    downgrade = _offline_sql_downgrade(migration)
    expected = _expected_grants()

    assert _grants(upgrade) == expected
    assert _revokes(downgrade) == expected
    assert set(re.findall(r"ON TABLE ([\w.]+)", upgrade)) == TABLES
    assert "ON SEQUENCE" not in upgrade
    assert not re.search(r"GRANT\s+(?:INSERT|UPDATE|SELECT)\s+ON TABLE", upgrade)
    assert not re.search(r"GRANT\s+[^;]*(?:DELETE|TRUNCATE)", upgrade)
    assert "DELETE" not in upgrade
    assert "TRUNCATE" not in upgrade


def test_insert_only_tables_have_no_update_grant() -> None:
    upgrade = offline_sql(_migration())

    for table in (
        "public.krx_official_daily",
        "public.krx_official_daily_market_completions",
    ):
        assert not re.search(rf"GRANT UPDATE \([^)]*\) ON TABLE {table}", upgrade)


def test_grants_require_group_and_login_and_warn_when_missing() -> None:
    upgrade = offline_sql(_migration())

    assert f"rolname = '{WRITER}'" in upgrade
    assert f"rolname = '{LOGIN}'" in upgrade
    assert (
        "Market-data grants skipped: writer grant group or login is absent" in upgrade
    )
    for table in TABLES:
        assert f"pg_catalog.to_regclass('{table}')" in upgrade
        assert f"Missing market-data writer grant object {table}" in upgrade


def test_migration_leaves_existing_mutation_guards_unchanged() -> None:
    migration = _migration()
    upgrade = offline_sql(migration)
    downgrade = _offline_sql_downgrade(migration)

    for sql in (upgrade, downgrade):
        assert "CREATE TRIGGER" not in sql
        assert "DROP TRIGGER" not in sql
        assert "CREATE OR REPLACE FUNCTION" not in sql
        assert "DROP FUNCTION" not in sql


def test_requested_columns_exist_on_models_and_test_is_sharded() -> None:
    from app.models.kr_symbol_universe import KRSymbolUniverse
    from app.models.kr_trading_flags import KRSymbolTradingFlag
    from app.models.krx_official_daily import (
        KRXOfficialDaily,
        KRXOfficialDailyMarketCompletion,
    )
    from app.models.upbit_symbol_universe import UpbitSymbolUniverse
    from app.models.us_symbol_universe import USSymbolUniverse

    model_tables = {
        "public.kr_symbol_trading_flags": KRSymbolTradingFlag.__table__,
        "public.krx_official_daily": KRXOfficialDaily.__table__,
        "public.krx_official_daily_market_completions": (
            KRXOfficialDailyMarketCompletion.__table__
        ),
        "public.kr_symbol_universe": KRSymbolUniverse.__table__,
        "public.us_symbol_universe": USSymbolUniverse.__table__,
        "public.upbit_symbol_universe": UpbitSymbolUniverse.__table__,
    }
    for table in TABLES:
        model_columns = set(model_tables[table].columns.keys())
        assert set(SELECT_COLUMNS[table]) <= model_columns, table
        assert set(INSERT_COLUMNS[table]) <= model_columns, table
        assert set(UPDATE_COLUMNS.get(table, ())) <= model_columns, table

    for table in (
        "public.kr_symbol_universe",
        "public.us_symbol_universe",
        "public.upbit_symbol_universe",
    ):
        assert tuple(model_tables[table].columns.keys()) == SELECT_COLUMNS[table]

    test_file = "tests/test_hk9631_writer_grants_migration.py"
    manifests = sorted((ROOT / "ci_shards").glob("shard-*.txt"))
    assignments = [
        manifest.name
        for manifest in manifests
        if test_file in manifest.read_text(encoding="utf-8").splitlines()
    ]
    assert len(assignments) == 1


def test_contract_names_the_six_tables_and_fillwire_cutover_role() -> None:
    contract = (
        ROOT / "docs/agent-contracts/market-data-and-screener-contracts.md"
    ).read_text(encoding="utf-8")

    assert REVISION in contract
    assert (
        "fillwire는 cutover 뒤 이 여섯 표를 `at_marketdata_writer`로 쓴다" in contract
    )
    for table in TABLES:
        assert table in contract

    writer_contract = (ROOT / "docs/contracts/market-data-writer.md").read_text(
        encoding="utf-8"
    )
    assert f"alembic upgrade --sql {PREVIOUS}:{REVISION}" in writer_contract
    for table in TABLES:
        cells = [f"`{table}`"]
        for columns in (SELECT_COLUMNS, INSERT_COLUMNS, UPDATE_COLUMNS):
            cells.append(
                ", ".join(f"`{column}`" for column in columns.get(table, ())) or "없음"
            )
        assert "| " + " | ".join(cells) + " |" in writer_contract


def test_universe_grants_cover_orm_new_symbol_insert_columns() -> None:
    from types import SimpleNamespace

    from sqlalchemy import inspect
    from sqlalchemy.dialects import postgresql
    from sqlalchemy.orm import persistence

    from app.models.kr_symbol_universe import KRSymbolUniverse
    from app.models.upbit_symbol_universe import UpbitSymbolUniverse
    from app.models.us_symbol_universe import USSymbolUniverse

    dialect = postgresql.dialect()
    connection = SimpleNamespace(dialect=dialect)
    inserts = (
        KRSymbolUniverse(
            symbol="005930",
            name="Samsung",
            exchange="KOSPI",
            nxt_eligible=True,
            is_active=True,
        ),
        USSymbolUniverse(
            symbol="AAPL",
            exchange="NASDAQ",
            name_kr="",
            name_en="Apple",
            is_active=True,
        ),
        UpbitSymbolUniverse(
            market="KRW-BTC",
            quote_currency="KRW",
            base_currency="BTC",
            korean_name="비트코인",
            english_name="Bitcoin",
            market_warning="NONE",
            market_event=None,
            market_event_observed_at=None,
            is_active=True,
        ),
    )
    sql = offline_sql(_migration())
    for row in inserts:
        state = inspect(row)
        table = state.mapper.local_table
        # Use the flush collector so omitted nullable fields become explicit NULL
        # where the ORM emits them. A Core insert alone misses those columns.
        ((_, _, params, _, _, _, _, _),) = persistence._collect_insert_commands(
            table, [(state, state.dict, state.mapper, connection)]
        )
        compiled = (
            table.insert().values(params).return_defaults().compile(dialect=dialect)
        )
        target = f"public.{table.name}"
        insert = re.search(rf"GRANT INSERT \(([^)]+)\) ON TABLE {target} ", sql)
        select = re.search(rf"GRANT SELECT \(([^)]+)\) ON TABLE {target} ", sql)
        assert insert is not None and select is not None
        assert set(compiled.params) == set(insert[1].split(", ")), target
        assert {column.key for column in compiled.returning} <= set(
            select[1].split(", ")
        )
