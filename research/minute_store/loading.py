"""Shared pieces of the corpus loaders: results, batching, the null store."""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any

BATCH_ROWS = 50_000


class LoaderRefused(RuntimeError):
    """A guard stopped the load before any row was read or written."""


@dataclass
class LoadReport:
    corpus: str
    files_total: int = 0
    files_done: int = 0
    files_skipped_resume: int = 0
    files_error: int = 0
    rows_read: int = 0
    rows_inserted: int = 0
    errors: list[dict[str, str]] = field(default_factory=list)
    checks: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.files_error == 0 and all(
            check.get("ok", True) for check in self.checks.values()
        )

    def as_dict(self) -> dict[str, Any]:
        return {**self.__dict__, "ok": self.ok}


def chunked(
    rows: Iterable[Sequence[Any]], size: int = BATCH_ROWS
) -> Iterator[list[Sequence[Any]]]:
    batch: list[Sequence[Any]] = []
    for row in rows:
        batch.append(row)
        if len(batch) >= size:
            yield batch
            batch = []
    if batch:
        yield batch


class NullStore:
    """--dry-run: reads and validates, writes nothing, remembers in memory."""

    def __init__(self) -> None:
        self._done: dict[str, int] = {}

    async def loaded_files(self, corpus: str) -> set[str]:
        return set()

    async def load_batch(self, table: str, rows: Iterable[Sequence[Any]]) -> int:
        return 0

    async def record_load(self, record: dict[str, Any]) -> None:
        if record["status"] == "done":
            self._done[record["file_key"]] = record["rows_read"]

    async def load_totals(self, corpus: str) -> tuple[int, int]:
        return len(self._done), sum(self._done.values())

    async def close(self) -> None:
        return None
