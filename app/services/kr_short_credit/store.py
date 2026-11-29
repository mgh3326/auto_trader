"""The single writer for the KR short/lending/credit tables (hk 7288).

Insert-only: ``ON CONFLICT DO NOTHING`` keeps the first observation, so a rerun
inserts zero rows and never rewrites ``first_received_at``. The database triggers
reject UPDATE, DELETE and TRUNCATE for every role.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.kr_short_credit import (
    KRCreditTradesDaily,
    KRSecuritiesLendingDaily,
    KRShortSellingDaily,
)
from app.services.kr_short_credit.rows import SymbolRows

_CHUNK_ROWS = 500


async def _insert(
    session: AsyncSession, model: Any, rows: Sequence[dict[str, Any]]
) -> int:
    inserted = 0
    for start in range(0, len(rows), _CHUNK_ROWS):
        chunk = list(rows[start : start + _CHUNK_ROWS])
        result = await session.execute(
            insert(model).values(chunk).on_conflict_do_nothing()
        )
        inserted += int(result.rowcount or 0)
    return inserted


async def insert_symbol_rows(session: AsyncSession, rows: SymbolRows) -> dict[str, int]:
    """Insert one symbol's rows; returns inserted counts (existing keys count as 0)."""
    counts = {
        "kr_short_selling_daily": await _insert(
            session, KRShortSellingDaily, rows.short_selling
        ),
        "kr_securities_lending_daily": await _insert(
            session, KRSecuritiesLendingDaily, rows.securities_lending
        ),
        "kr_credit_trades_daily": await _insert(
            session, KRCreditTradesDaily, rows.credit_trades
        ),
    }
    await session.flush()
    return counts
