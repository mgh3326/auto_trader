"""The single writer for the KOFIA FreeSIS daily tables (hk 8200).

Insert-only: ``ON CONFLICT DO NOTHING`` keeps the first observation, so a rerun inserts
zero rows and never rewrites ``first_received_at``. The database triggers reject UPDATE,
DELETE and TRUNCATE for every role.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.kofia_freesis import (
    KofiaCreditBalanceDaily,
    KofiaMarketFundsDaily,
    KofiaSecuritiesLendingDaily,
)
from app.services.kofia_freesis.series import (
    CREDIT_BALANCE,
    MARKET_FUNDS,
    SECURITIES_LENDING,
    SeriesSpec,
)

_CHUNK_ROWS = 500
MODELS: dict[str, Any] = {
    MARKET_FUNDS.name: KofiaMarketFundsDaily,
    CREDIT_BALANCE.name: KofiaCreditBalanceDaily,
    SECURITIES_LENDING.name: KofiaSecuritiesLendingDaily,
}


async def insert_rows(
    session: AsyncSession, spec: SeriesSpec, rows: Sequence[dict[str, Any]]
) -> int:
    """Insert rows for one series; returns the inserted count (existing dates count 0)."""
    model = MODELS[spec.name]
    inserted = 0
    for start in range(0, len(rows), _CHUNK_ROWS):
        chunk = list(rows[start : start + _CHUNK_ROWS])
        result = await session.execute(
            insert(model).values(chunk).on_conflict_do_nothing()
        )
        inserted += int(result.rowcount or 0)
    await session.flush()
    return inserted
