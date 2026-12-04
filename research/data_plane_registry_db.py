"""Database writer for validated research data-plane partition records."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


async def insert_partitions(rows: list[Mapping[str, Any]], database_url: str) -> int:
    """Insert rows idempotently using ON CONFLICT DO NOTHING."""
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    if not rows:
        return 0
    engine = create_async_engine(database_url)
    statement = text("""
        INSERT INTO research.data_plane_partitions (
            market, dataset, partition_date, version, manifest_sha256,
            row_count, coverage_ratio, gap_reason, file_path, file_sha256,
            file_bytes, served_by, available_at
        ) VALUES (
            :market, :dataset, :partition_date, :version, :manifest_sha256,
            :row_count, :coverage_ratio, :gap_reason, :file_path, :file_sha256,
            :file_bytes, :served_by, :available_at
        ) ON CONFLICT DO NOTHING
        RETURNING 1
    """)
    try:
        async with engine.begin() as connection:
            inserted = 0
            for row in rows:
                result = await connection.execute(statement, row)
                inserted += result.scalar_one_or_none() is not None
            return inserted
    finally:
        await engine.dispose()
