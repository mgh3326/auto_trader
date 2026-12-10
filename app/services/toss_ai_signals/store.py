"""The single writer for the Toss AI signal tables (hk 7857).

Insert-only: ``ON CONFLICT DO NOTHING`` keeps the first observation, so a
rerun inserts zero rows and never rewrites ``first_received_at``. The caller
aggregates all capture lines first so each trace is inserted once with its
earliest captured ``received_at``. The database triggers reject UPDATE,
DELETE and TRUNCATE for every role.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.toss_ai_signals import TossAISignal, TossAISignalNews

_CHUNK_ROWS = 500
_PAYLOAD_COLUMNS = ("issue_payload", "related_payload")


async def _insert(session: AsyncSession, model: Any, rows: list[dict[str, Any]]) -> int:
    inserted = 0
    for start in range(0, len(rows), _CHUNK_ROWS):
        chunk = rows[start : start + _CHUNK_ROWS]
        result = await session.execute(
            insert(model).values(chunk).on_conflict_do_nothing()
        )
        inserted += int(result.rowcount or 0)
    return inserted


async def insert_signals(
    session: AsyncSession,
    signals: list[dict[str, Any]],
    news: list[dict[str, Any]],
) -> dict[str, int]:
    """Insert aggregated signal and news rows; existing keys count as 0."""
    # The raw issue/related payload columns are NOT NULL in the schema, so a
    # parsed ``None`` is written as an empty object (hk 8668: no payload kept).
    for row in signals:
        for column in _PAYLOAD_COLUMNS:
            if row.get(column) is None:
                row[column] = {}
    counts = {
        "toss_ai_signals": await _insert(session, TossAISignal, signals),
        "toss_ai_signal_news": await _insert(session, TossAISignalNews, news),
    }
    await session.flush()
    return counts
