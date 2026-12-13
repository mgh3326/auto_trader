"""asyncpg access to the research Postgres. The DSN comes from RESEARCH_PG_DSN only.

The DSN is never printed or put in an error message. This module opens no
connection at import time; tests inject a fake connection.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any, Protocol

from .columns import LOAD_COLUMNS, TABLE_COLUMNS, TABLE_CONFLICT

DSN_ENV = "RESEARCH_PG_DSN"
SQL_DIR = Path(__file__).parent


class DsnMissing(RuntimeError):
    pass


class Store(Protocol):
    """What the loaders need from storage."""

    async def loaded_files(self, corpus: str) -> set[str]: ...

    async def load_batch(self, table: str, rows: Iterable[Sequence[Any]]) -> int: ...

    async def record_load(self, record: dict[str, Any]) -> None: ...

    async def load_totals(self, corpus: str) -> tuple[int, int]: ...

    async def close(self) -> None: ...


def insert_sql(table: str, staging: str) -> str:
    cols = ", ".join(TABLE_COLUMNS[table])
    conflict = ", ".join(TABLE_CONFLICT[table])
    return (
        f"INSERT INTO {table} ({cols}) SELECT {cols} FROM {staging} "
        f"ON CONFLICT ({conflict}) DO NOTHING"
    )


def _affected(status: str) -> int:
    """asyncpg command tag 'INSERT 0 n' -> n."""
    return int(status.rsplit(" ", 1)[-1])


class PgStore:
    """Single-connection store; every write unit is one transaction."""

    def __init__(self, conn: Any) -> None:
        self._conn = conn

    @classmethod
    async def connect(cls) -> PgStore:
        dsn = os.environ.get(DSN_ENV)
        if not dsn:
            raise DsnMissing(f"{DSN_ENV} is not set (Infisical /research-db)")
        import asyncpg

        return cls(await asyncpg.connect(dsn))

    async def close(self) -> None:
        await self._conn.close()

    async def init_schema(self, *, compression: bool = True) -> None:
        for name in (
            ("schema.sql", "compression.sql") if compression else ("schema.sql",)
        ):
            await self._conn.execute((SQL_DIR / name).read_text(encoding="utf-8"))

    async def _insert_rows(self, table: str, rows: Iterable[Sequence[Any]]) -> int:
        staging = f"_stage_{table}"
        await self._conn.execute(
            f"CREATE TEMP TABLE {staging} (LIKE {table} INCLUDING DEFAULTS) "
            "ON COMMIT DROP"
        )
        await self._conn.copy_records_to_table(
            staging, records=list(rows), columns=list(TABLE_COLUMNS[table])
        )
        return _affected(await self._conn.execute(insert_sql(table, staging)))

    async def loaded_files(self, corpus: str) -> set[str]:
        records = await self._conn.fetch(
            "SELECT file_key FROM load_manifest WHERE corpus = $1 AND status = 'done'",
            corpus,
        )
        return {r["file_key"] for r in records}

    async def load_totals(self, corpus: str) -> tuple[int, int]:
        """(done files, rows read) over the corpus's done files."""
        row = await self._conn.fetchrow(
            "SELECT count(DISTINCT file_key) AS files, "
            "coalesce(sum(rows_read), 0) AS rows FROM ("
            "SELECT DISTINCT ON (file_key) file_key, rows_read FROM load_manifest "
            "WHERE corpus = $1 AND status = 'done' ORDER BY file_key, id DESC) d",
            corpus,
        )
        return int(row["files"]), int(row["rows"])

    async def load_batch(self, table: str, rows: Iterable[Sequence[Any]]) -> int:
        async with self._conn.transaction():
            return await self._insert_rows(table, rows)

    async def record_load(self, record: dict[str, Any]) -> None:
        cols = ", ".join(LOAD_COLUMNS)
        marks = ", ".join(f"${i + 1}" for i in range(len(LOAD_COLUMNS)))
        await self._conn.execute(
            f"INSERT INTO load_manifest ({cols}) VALUES ({marks})",
            *[record[c] for c in LOAD_COLUMNS],
        )
