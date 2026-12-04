from __future__ import annotations

import asyncio

import pytest

from research.data_plane_registry_db import insert_partitions


class _Result:
    def __init__(self, inserted):
        self.inserted = inserted

    def scalar_one_or_none(self):
        return 1 if self.inserted else None


class _Connection:
    def __init__(self):
        self.keys = set()

    async def execute(self, statement, params):
        assert "ON CONFLICT DO NOTHING" in str(statement)
        assert "RETURNING 1" in str(statement)
        key = tuple(
            params[name]
            for name in (
                "market",
                "dataset",
                "partition_date",
                "version",
                "manifest_sha256",
            )
        )
        inserted = key not in self.keys
        self.keys.add(key)
        return _Result(inserted)


class _Transaction:
    def __init__(self, connection):
        self.connection = connection

    async def __aenter__(self):
        return self.connection

    async def __aexit__(self, *_args):
        return None


class _Engine:
    def __init__(self):
        self.connection = _Connection()

    def begin(self):
        return _Transaction(self.connection)

    async def dispose(self):
        return None


@pytest.mark.unit
def test_db_writer_counts_two_partition_insert_and_conflict_retry(monkeypatch):
    engine = _Engine()
    monkeypatch.setattr(
        "sqlalchemy.ext.asyncio.create_async_engine", lambda _url: engine
    )
    rows = [
        {
            "market": "kr",
            "dataset": "bars_1d",
            "partition_date": f"2026-10-{day}",
            "version": "data-plane-v1",
            "manifest_sha256": str(day) * 64,
        }
        for day in ("29", "30")
    ]

    first = asyncio.run(insert_partitions(rows, "postgresql+asyncpg://unused"))
    second = asyncio.run(insert_partitions(rows, "postgresql+asyncpg://unused"))

    assert first == 2
    assert second == 0
