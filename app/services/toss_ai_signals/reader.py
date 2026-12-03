"""SELECT-only readers for stored Toss AI signals (hk 7857).

Two consumers share this module:

* the MCP tool ``get_toss_ai_signals`` (stored rows with their external
  reference labels), and
* the candidate scorer (hk 7856): ``read_latest_signal_before`` returns the
  latest signal per symbol observed (provider ``createdAt``), received (our
  ``first_received_at``) and stored (``ingested_at``) before a cutoff, mapped
  to +1/-1, or missing with a reason. Unknown values are never zero.

``first_received_at`` is the receipt of the detail line that supplied the
row's values; ``ingested_at`` is when the loader committed it (server clock).
A cutoff before the commit therefore sees nothing, so a historical score can be
reproduced rather than changing once the loader catches up.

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
    """Map a stored Toss direction to +1/-1; unknown values stay missing.

    The real payload encodes direction as integer ``1``/``-1`` (stored as the
    text ``"1"``/``"-1"``); text tokens such as ``BUY`` keep working. ``0`` and
    anything else is missing.
    """
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw in (1, -1) else None
    if not isinstance(raw, str):
        return None
    token = raw.strip().casefold()
    if token in ("1", "+1"):
        return 1
    if token == "-1":
        return -1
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
    observed_at: dt.datetime | None = None
    first_received_at: dt.datetime | None = None
    ingested_at: dt.datetime | None = None


def _signal_dict(row: Any, news: list[dict[str, Any]]) -> dict[str, Any]:
    observed = row.observed_at
    received = row.first_received_at
    ingested = row.ingested_at
    base_date = row.base_date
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
        "base_date": base_date.isoformat() if base_date is not None else None,
        "observed_at": observed.isoformat() if observed is not None else None,
        "observed_at_raw": row.observed_at_raw,
        "first_received_at": received.isoformat() if received is not None else None,
        "ingested_at": ingested.isoformat() if ingested is not None else None,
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

    The provider observation (``observed_at``), our receipt
    (``first_received_at``) and the commit (``ingested_at``) must all be at or
    before ``cutoff``. Rows without a parsable provider time cannot prove they
    were observed in time, so they never qualify here (the MCP read still shows
    them). The receipt is the detail line's receipt, so the direction and
    ``observed_at`` the row exposes were both captured by then.
    """
    statement = (
        select(TossAISignal)
        .where(
            TossAISignal.symbol == symbol,
            TossAISignal.first_received_at <= cutoff,
            TossAISignal.ingested_at <= cutoff,
            TossAISignal.observed_at.is_not(None),
            TossAISignal.observed_at <= cutoff,
        )
        .order_by(
            desc(TossAISignal.observed_at),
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
            observed_at=row.observed_at,
            first_received_at=row.first_received_at,
            ingested_at=row.ingested_at,
        )
    return ScoringSignal(
        symbol=symbol,
        direction=sign,
        reason="signal_before_cutoff",
        trace_id=row.trace_id,
        observed_at=row.observed_at,
        first_received_at=row.first_received_at,
        ingested_at=row.ingested_at,
    )
