from __future__ import annotations

from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

pytestmark = [pytest.mark.asyncio, pytest.mark.integration]

SQL_FILE = Path(__file__).resolve().parents[2] / "scripts/sql/pg_restore_row_counts.sql"


def _generating_query() -> str:
    sql = SQL_FILE.read_text()
    query = sql.split("SELECT format(", 1)[1].rsplit("\\gexec", 1)[0]
    return "SELECT format(" + query


@pytest_asyncio.fixture
async def conn() -> AsyncConnection:
    from app.core.db import engine
    from tests._run_owned_database import validate_run_owned_database_url

    validate_run_owned_database_url(engine.url)
    async with engine.connect() as connection:
        try:
            yield connection
        finally:
            await connection.rollback()


async def _generated_statements(conn: AsyncConnection) -> list[str]:
    return list((await conn.execute(text(_generating_query()))).scalars())


async def _server_formatted_statement(
    conn: AsyncConnection, schema: str, table: str
) -> str:
    statement = await conn.scalar(
        text(
            "SELECT format("
            "'SELECT %L || ''='' || count(*) FROM %I.%I;', "
            ":schema || '.' || :table, :schema, :table)"
        ),
        {"schema": schema, "table": table},
    )
    assert statement is not None
    return statement


async def test_generated_query_counts_empty_and_quoted_tables(
    conn: AsyncConnection,
) -> None:
    schema = "restore count schema"
    quoted_table = "quoted table"
    await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    await conn.execute(text(f'CREATE TABLE "{schema}"."{quoted_table}" (id integer)'))
    await conn.execute(
        text(f'INSERT INTO "{schema}"."{quoted_table}" VALUES (1), (2), (3)')
    )
    await conn.execute(text(f'CREATE TABLE "{schema}".empty_table (id integer)'))

    statements = await _generated_statements(conn)
    counts: dict[str, str] = {}
    for table in (quoted_table, "empty_table"):
        statement = await _server_formatted_statement(conn, schema, table)
        assert statement in statements
        row = (await conn.execute(text(statement))).scalar_one()
        label, count = row.rsplit("=", 1)
        counts[label] = count

    assert counts == {
        f"{schema}.{quoted_table}": "3",
        f"{schema}.empty_table": "0",
    }


async def test_timescale_chunks_are_excluded_and_materialization_is_included(
    conn: AsyncConnection,
) -> None:
    installed = await conn.scalar(
        text("SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'timescaledb')")
    )
    if not installed:
        pytest.skip("TimescaleDB extension is not installed in this CI database")

    schema = "restore_count_timescale"
    await conn.execute(text(f'CREATE SCHEMA "{schema}"'))
    await conn.execute(
        text(
            f'CREATE TABLE "{schema}".events '
            "(observed_at timestamptz NOT NULL, value integer NOT NULL)"
        )
    )
    await conn.execute(
        text("SELECT create_hypertable(:target, 'observed_at')"),
        {"target": f"{schema}.events"},
    )
    await conn.execute(text(f'INSERT INTO "{schema}".events VALUES (now(), 1)'))
    await conn.execute(
        text(
            f'CREATE MATERIALIZED VIEW "{schema}".events_1m '
            "WITH (timescaledb.continuous) AS "
            "SELECT time_bucket('1 minute', observed_at) AS bucket, count(*) AS n "
            f'FROM "{schema}".events GROUP BY bucket WITH NO DATA'
        )
    )
    materialized = await conn.execute(
        text(
            "SELECT materialization_hypertable_schema, "
            "materialization_hypertable_name "
            "FROM timescaledb_information.continuous_aggregates "
            "WHERE view_schema = :schema AND view_name = 'events_1m'"
        ),
        {"schema": schema},
    )
    materialized_schema, materialized_table = materialized.one()

    chunk = await conn.execute(
        text(
            "SELECT chunk_schema, chunk_name "
            "FROM timescaledb_information.chunks "
            "WHERE hypertable_schema = :schema AND hypertable_name = 'events'"
        ),
        {"schema": schema},
    )
    chunk_schema, chunk_name = chunk.one()

    statements = await _generated_statements(conn)
    parent_statement = await _server_formatted_statement(conn, schema, "events")
    materialized_statement = await _server_formatted_statement(
        conn, materialized_schema, materialized_table
    )
    chunk_statement = await _server_formatted_statement(conn, chunk_schema, chunk_name)
    assert parent_statement in statements
    assert materialized_statement in statements
    assert chunk_statement not in statements

    parent_row = (await conn.execute(text(parent_statement))).scalar_one()
    materialized_row = (await conn.execute(text(materialized_statement))).scalar_one()
    assert parent_row.rsplit("=", 1)[0] == f"{schema}.events"
    assert materialized_row.rsplit("=", 1)[0] == (
        f"{materialized_schema}.{materialized_table}"
    )
