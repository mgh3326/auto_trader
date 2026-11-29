"""The single writer for ``kr_krx_short_balance_daily`` (hk 7347).

Insert-only: ``ON CONFLICT DO NOTHING`` on the primary key keeps the first insert, so
a rerun of the same extract inserts zero rows. Database triggers reject UPDATE, DELETE
and TRUNCATE for every role.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.krx_short_balance import KrxShortBalanceDaily

_CHUNK_ROWS = 1000


async def insert_rows(session: AsyncSession, rows: Sequence[dict[str, Any]]) -> int:
    """Insert rows; returns how many were new. Existing keys count as zero."""
    inserted = 0
    for start in range(0, len(rows), _CHUNK_ROWS):
        chunk = list(rows[start : start + _CHUNK_ROWS])
        result = await session.execute(
            insert(KrxShortBalanceDaily)
            .values(chunk)
            .on_conflict_do_nothing(index_elements=["trade_date", "market", "symbol"])
        )
        inserted += int(result.rowcount or 0)
    await session.flush()
    return inserted
