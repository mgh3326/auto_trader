"""In-memory Store with the research tables' unique-key semantics. No database."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any

from research.minute_store.columns import TABLE_COLUMNS, TABLE_CONFLICT


class FakeStore:
    def __init__(self) -> None:
        self.tables: dict[str, dict[tuple[Any, ...], dict[str, Any]]] = {
            "kr_minute_bars": {},
            "us_minute_bars": {},
        }
        self.loads: list[dict[str, Any]] = []
        self.batches = 0

    async def loaded_files(self, corpus: str) -> set[str]:
        return {
            r["file_key"]
            for r in self.loads
            if r["corpus"] == corpus and r["status"] == "done"
        }

    async def load_batch(self, table: str, rows: Iterable[Sequence[Any]]) -> int:
        self.batches += 1
        columns = TABLE_COLUMNS[table]
        inserted = 0
        for row in rows:
            record = dict(zip(columns, row, strict=True))
            key = tuple(record[c] for c in TABLE_CONFLICT[table])
            if key not in self.tables[table]:
                self.tables[table][key] = record
                inserted += 1
        return inserted

    async def record_load(self, record: dict[str, Any]) -> None:
        self.loads.append(record)

    async def load_totals(self, corpus: str) -> tuple[int, int]:
        done = {
            r["file_key"]: r["rows_read"]
            for r in self.loads
            if r["corpus"] == corpus and r["status"] == "done"
        }
        return len(done), sum(done.values())

    async def close(self) -> None:
        return None
