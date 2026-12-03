"""hk 8200: read-only offer evidence for requested symbols with no stored minute.

A symbol that a mover list or the screener admitted on the session date was *offered*
to the collector, even if no run targeted it. The diagnostic uses this to tell
``not_selected`` (nothing offered it) from ``offered_unread``.

SELECT only. The caller owns the transaction (``READ ONLY``, 8 s timeout) and runs
these statements inside it. Kept out of ``scripts/diagnose_session_coverage.py`` so
that script keeps reading only the research minute tables.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

#: IANA zone whose calendar day the session date names, per market.
MARKET_ZONE = {"kr": "Asia/Seoul", "us": "America/New_York"}

OFFERED_MOVERS = text(
    "SELECT DISTINCT symbol FROM invest_momentum_event_snapshots "
    "WHERE market = :market AND trading_date = :session_date "
    "AND symbol = ANY(CAST(:symbols AS text[]))"
)
OFFERED_PICKS = text(
    "SELECT DISTINCT symbol FROM review.screener_pick_log "
    "WHERE market = :market AND admission = 'admitted' "
    "AND symbol = ANY(CAST(:symbols AS text[])) "
    "AND CAST(recorded_at AT TIME ZONE :zone AS date) = :session_date"
)


async def read_offered_symbols(
    conn: AsyncConnection,
    *,
    market: str,
    session_date: date,
    symbols: Sequence[str],
) -> frozenset[str]:
    """Requested symbols that a mover row or an admitted pick offered that day.

    Futures have neither source, so they return an empty set (the caller then
    reports no offer evidence rather than a claim).
    """
    zone = MARKET_ZONE.get(market)
    if zone is None or not symbols:
        return frozenset()
    params = {
        "market": market,
        "session_date": session_date,
        "symbols": list(symbols),
        "zone": zone,
    }
    movers = await conn.execute(OFFERED_MOVERS, params)
    picks = await conn.execute(OFFERED_PICKS, params)
    return frozenset(row[0] for row in movers) | frozenset(row[0] for row in picks)
