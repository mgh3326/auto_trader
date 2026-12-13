from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Any

import pytest

from research.minute_store import cli
from research.minute_store.columns import TABLE_COLUMNS, TABLE_CONFLICT
from research.minute_store.db import DSN_ENV, DsnMissing, PgStore, insert_sql

SQL = Path(__file__).resolve().parents[3] / "research" / "minute_store"


class FakeConn:
    def __init__(self, tags: list[str] | None = None) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.tags = tags or []
        self.in_tx = 0

    def transaction(self):
        conn = self

        class _Tx:
            async def __aenter__(self_inner):
                conn.in_tx += 1
                conn.calls.append(("begin", None))

            async def __aexit__(self_inner, *exc):
                conn.in_tx -= 1
                conn.calls.append(("end", None))

        return _Tx()

    async def execute(self, sql: str, *args: Any) -> str:
        self.calls.append(("execute", sql))
        return self.tags.pop(0) if self.tags and sql.startswith("INSERT") else "OK"

    async def copy_records_to_table(self, table: str, *, records, columns) -> str:
        self.calls.append(("copy", (table, len(records), tuple(columns))))
        return "COPY"

    async def fetchrow(self, sql: str, *args: Any):
        self.calls.append(("fetchrow", args))
        return {"files": 2, "rows": 9}

    async def fetch(self, sql: str, *args: Any):
        return [{"file_key": "a"}]

    async def close(self) -> None:
        self.calls.append(("close", None))


def run(coro):
    return asyncio.run(coro)


def test_insert_is_on_conflict_do_nothing_on_the_table_unique_key() -> None:
    for table, key in TABLE_CONFLICT.items():
        sql = insert_sql(table, "stage")
        assert f"ON CONFLICT ({', '.join(key)}) DO NOTHING" in sql
        assert ", ".join(TABLE_COLUMNS[table]) in sql


def test_load_batch_copies_into_a_staging_table_in_one_transaction() -> None:
    conn = FakeConn(tags=["INSERT 0 2"])
    store = PgStore(conn)
    rows = [("v",) * len(TABLE_COLUMNS["us_minute_bars"])] * 3
    assert run(store.load_batch("us_minute_bars", rows)) == 2
    kinds = [c[0] for c in conn.calls]
    assert kinds == ["begin", "execute", "copy", "execute", "end"]
    assert "ON COMMIT DROP" in conn.calls[1][1]
    assert conn.calls[2][1] == (
        "_stage_us_minute_bars",
        3,
        tuple(TABLE_COLUMNS["us_minute_bars"]),
    )


def test_load_totals_and_loaded_files() -> None:
    store = PgStore(FakeConn())
    assert run(store.load_totals("c")) == (2, 9)
    assert run(store.loaded_files("c")) == {"a"}


def test_missing_dsn_is_an_error_that_names_only_the_variable(monkeypatch) -> None:
    monkeypatch.delenv(DSN_ENV, raising=False)
    with pytest.raises(DsnMissing) as exc:
        run(PgStore.connect())
    assert DSN_ENV in str(exc.value)


def test_cli_init_applies_schema_and_compression_unless_disabled(capsys) -> None:
    applied: list[bool] = []

    class Store:
        async def init_schema(self, *, compression: bool) -> None:
            applied.append(compression)

        async def close(self) -> None:
            return None

    async def make() -> Store:
        return Store()

    assert cli.main(["init"], make_store=make) == 0
    assert cli.main(["init", "--no-compression-policy"], make_store=make) == 0
    assert applied == [True, False]


def test_cli_without_dsn_exits_2_and_prints_no_dsn(monkeypatch, capsys) -> None:
    monkeypatch.delenv(DSN_ENV, raising=False)
    monkeypatch.setenv(DSN_ENV, "")
    assert cli.main(["init"]) == 2
    assert "postgres" not in capsys.readouterr().err


def test_schema_declares_the_contract_tables_keys_and_policies() -> None:
    schema = (SQL / "schema.sql").read_text()
    for table in (
        "kr_minute_bars",
        "us_minute_bars",
        "backfill_manifest",
        "load_manifest",
    ):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in schema
    assert "UNIQUE (venue, symbol, time_utc, source)" in schema
    assert "UNIQUE (symbol, time_utc, source)" in schema
    assert schema.count("create_hypertable(") == 2 and "if_not_exists => TRUE" in schema
    assert schema.count("batch_id LIKE '%backfill%'") == 2
    assert "'KRX', 'NXT', 'COMBINED'" in schema
    compression = (SQL / "compression.sql").read_text()
    assert compression.count("add_compression_policy(") == 2
    assert compression.count("INTERVAL '30 days'") == 2
    # every statement is idempotent
    assert not re.search(r"CREATE TABLE (?!IF NOT EXISTS)", schema)


def test_table_columns_match_the_schema_file() -> None:
    schema = (SQL / "schema.sql").read_text()
    for table, columns in TABLE_COLUMNS.items():
        body = re.search(
            rf"CREATE TABLE IF NOT EXISTS {table} \((.*?)\n\);", schema, re.S
        )
        assert body
        declared = [
            line.split()[0]
            for line in body.group(1).splitlines()
            if line.strip() and not line.strip().startswith(("UNIQUE", "--"))
        ]
        assert declared == list(columns)
