"""Sole writer for the candidate snapshot tables (hk 7356).

Insert-only: a stored snapshot is never updated. The caller owns the transaction.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.upbit_exec_candidates import (
    UpbitExecCandidateRow,
    UpbitExecCandidateSnapshot,
)
from app.services.upbit_exec_candidates import contracts as c
from app.services.upbit_exec_candidates.snapshot import CandidateRow


def row_values(snapshot_id: int, row: CandidateRow) -> dict[str, Any]:
    price = row.price
    return {
        "snapshot_id": snapshot_id,
        "market": row.market,
        "executable": row.executable,
        "reasons": list(row.reasons),
        "strength_rank_1h": price.strength_rank.get("1h"),
        "strength_rank_24h": price.strength_rank.get("24h"),
        "value_rank_24h": price.value_rank_24h,
        "relative_strength_1h_pp": price.relative_strength_pp.get("1h"),
        "relative_strength_24h_pp": price.relative_strength_pp.get("24h"),
        "traded_value_24h_krw": price.traded_value_24h_krw,
        "best_bid": row.book.best_bid,
        "best_ask": row.book.best_ask,
        "spread_bp": row.book.spread_bp,
        "book_received_at": row.book.received_at,
        "market_event_state": row.events.market_event_state,
        "deposit_withdrawal": row.events.deposit_withdrawal,
        "payload": row.as_dict(),
    }


async def insert_snapshot(
    session: AsyncSession,
    *,
    origin: str,
    observed_at: datetime,
    anchor_at: datetime,
    universe_size: int,
    benchmark_known: bool,
    notice_feed: dict[str, Any],
    warnings: list[str],
    rows: Sequence[CandidateRow],
) -> int:
    """Insert one header and its rows; returns the new snapshot id."""
    result = await session.execute(
        insert(UpbitExecCandidateSnapshot)
        .values(
            observed_at=observed_at,
            anchor_at=anchor_at,
            origin=origin,
            rules_version=c.RULES_VERSION,
            params=c.params(),
            universe_size=universe_size,
            candidate_count=len(rows),
            executable_count=sum(1 for row in rows if row.executable),
            benchmark_known=benchmark_known,
            notice_feed=notice_feed,
            warnings=list(warnings),
        )
        .returning(UpbitExecCandidateSnapshot.id)
    )
    snapshot_id = int(result.scalar_one())
    if rows:
        await session.execute(
            insert(UpbitExecCandidateRow),
            [row_values(snapshot_id, row) for row in rows],
        )
    await session.flush()
    return snapshot_id
