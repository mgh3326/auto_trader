"""Sole writer for ``public.krx_short_daily`` (hk 7302).

Insert-only: an existing (symbol, session_date) row is never updated, so the first
received observation and its ``first_received_at`` survive every re-run. Rows go in
bounded chunks inside the caller's transaction; each row binds 20 parameters, so a
1,000-row chunk stays under asyncpg's 32,767 bound-parameter limit.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.krx_short_daily import KRXShortDaily

CHUNK_ROWS = 1000


async def insert_short_daily(
    session: AsyncSession,
    *,
    rows: Sequence[Mapping[str, Any]],
    first_received_at: datetime,
) -> int:
    """Insert rows once; returns the number of newly inserted rows."""
    inserted = 0
    for start in range(0, len(rows), CHUNK_ROWS):
        chunk = [
            {**row, "first_received_at": first_received_at}
            for row in rows[start : start + CHUNK_ROWS]
        ]
        result = await session.execute(
            insert(KRXShortDaily)
            .values(chunk)
            .on_conflict_do_nothing(index_elements=["symbol", "session_date"])
        )
        inserted += int(result.rowcount or 0)
    await session.flush()
    return inserted
