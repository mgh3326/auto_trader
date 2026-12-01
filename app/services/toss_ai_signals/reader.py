"""SELECT-only readers for stored Toss AI signals (hk 7857).

Two consumers share this module:

* the MCP tool ``get_toss_ai_signals`` (stored rows with their external
  reference labels), and
* the candidate scorer (hk 7856): ``read_latest_signal_before`` returns the
  latest signal per symbol both observed (provider ``createdAt``) and
  received (our ``first_received_at``) before a cutoff, mapped to +1/-1, or
  missing with a reason. Unknown values are never zero.

DB round trip is CI's; unit tests use a fake session.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass
from typing import Any

from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.toss_ai_signals import TossAISignal, TossAISignalNews

DIRECTION_UP = frozenset(
    {"buy", "b", "long", "bullish", "positive", "up", "매수", "상승"}
)
DIRECTION_DOWN = frozenset(
    {"sell", "s", "short", "bearish", "negative", "down", "매도", "하락"}
)


def direction_sign(raw: Any) -> int | None:
    """Map a stored Toss direction to +1/-1; unknown values stay missing."""
    if not isinstance(raw, str):
        return None
    token = raw.strip().casefold()
    if token in DIRECTION_UP:
        return 1
    if token in DIRECTION_DOWN:
        return -1
    return None


@dataclass(frozen=True)
class ScoringSignal:
    symbol: str
    direction: int | None
    reason: str
    trace_id: str | None = None
    provider_created_at: dt.datetime | None = None
    first_received_at: dt.datetime | None = None


def _signal_dict(row: Any, news: list[dict[str, Any]]) -> dict[str, Any]:
    created = row.provider_created_at
    received = row.first_received_at
    return {
        "trace_id": row.trace_id,
        "signal_id": row.signal_id,
        "symbol": row.symbol,
        "product_code": row.product_code,
        "asset_type": row.asset_type,
        "signal_direction": row.signal_direction,
        "direction_sign": direction_sign(row.signal_direction),
        "category_type": row.category_type,
        "investment_type": row.investment_type,
        "provider_created_at": created.isoformat() if created is not None else None,
        "first_received_at": received.isoformat() if received is not None else None,
        "profit_loss_rate": (
            str(row.profit_loss_rate) if row.profit_loss_rate is not None else None
        ),
        "reasoning_description": row.reasoning_description,
        "keywords": row.keywords,
        "news": news,
    }


async def read_signals(
    session: AsyncSession,
    symbol: str | None = None,
    since: dt.datetime | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    """Latest stored signals, newest receipt first, with nested news rows."""
    statement = select(TossAISignal)
    if symbol:
        statement = statement.where(TossAISignal.symbol == symbol)
    if since is not None:
        statement = statement.where(TossAISignal.first_received_at >= since)
    statement = statement.order_by(
        desc(TossAISignal.first_received_at), desc(TossAISignal.trace_id)
    ).limit(limit)
    result = await session.execute(statement)
    rows = list(result.scalars().all())
    if not rows:
        return []
    news_statement = select(TossAISignalNews).where(
        TossAISignalNews.trace_id.in_([row.trace_id for row in rows])
    )
    news_result = await session.execute(news_statement)
    grouped: dict[str, list[dict[str, Any]]] = {}
    for item in news_result.scalars().all():
        created = item.provider_created_at
        grouped.setdefault(item.trace_id, []).append(
            {
                "id": item.news_id,
                "source": item.news_source,
                "agency": item.agency_name,
                "title": item.title,
                "created_at": created.isoformat() if created is not None else None,
            }
        )
    return [_signal_dict(row, grouped.get(row.trace_id, [])) for row in rows]


async def read_latest_signal_before(
    session: AsyncSession, symbol: str, cutoff: dt.datetime
) -> ScoringSignal:
    """Latest PIT-provable signal for ``symbol`` at ``cutoff``.

    Both the provider observation (``provider_created_at``) and our receipt
    (``first_received_at``) must be at or before ``cutoff``. Rows without a
    parsable provider time cannot prove they were observed in time, so they
    never qualify here (the MCP read still shows them).
    """
    statement = (
        select(TossAISignal)
        .where(
            TossAISignal.symbol == symbol,
            TossAISignal.first_received_at <= cutoff,
            TossAISignal.provider_created_at.is_not(None),
            TossAISignal.provider_created_at <= cutoff,
        )
        .order_by(
            desc(TossAISignal.provider_created_at),
            desc(TossAISignal.first_received_at),
            desc(TossAISignal.trace_id),
        )
        .limit(1)
    )
    result = await session.execute(statement)
    row = result.scalars().first()
    if row is None:
        return ScoringSignal(
            symbol=symbol, direction=None, reason="no_signal_before_cutoff"
        )
    sign = direction_sign(row.signal_direction)
    if sign is None:
        return ScoringSignal(
            symbol=symbol,
            direction=None,
            reason="direction_unknown",
            trace_id=row.trace_id,
            provider_created_at=row.provider_created_at,
            first_received_at=row.first_received_at,
        )
    return ScoringSignal(
        symbol=symbol,
        direction=sign,
        reason="signal_before_cutoff",
        trace_id=row.trace_id,
        provider_created_at=row.provider_created_at,
        first_received_at=row.first_received_at,
    )
