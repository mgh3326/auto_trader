"""The single writer and reader for ``review.binance_usdm_income`` (hk 7369).

Insert-only: ``ON CONFLICT DO NOTHING`` on ``(income_type, tran_id)`` keeps
the first observation, so a rerun inserts zero rows and never rewrites
``first_received_at``. The database triggers reject UPDATE, DELETE and
TRUNCATE for every role; ``at_app`` holds SELECT and INSERT only.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.binance_usdm_income import BinanceUsdmIncome
from app.services.brokers.binance.futures_demo.dto import FuturesDemoIncomeEntry

from .types import IncomeRecord, income_time_ms_to_dt

_CHUNK_ROWS = 500


def income_row_values(
    entry: FuturesDemoIncomeEntry,
    *,
    signal_key: str | None,
    attribution: str,
    received_at: dt.datetime,
) -> dict[str, Any]:
    """Map one attributed income entry to its insert values (pure)."""
    return {
        "tran_id": entry.tran_id,
        "income_type": entry.income_type,
        "symbol": entry.symbol,
        "income": entry.income,
        "asset": entry.asset,
        "income_time": income_time_ms_to_dt(entry.time_ms),
        "trade_id": entry.trade_id,
        "info": entry.info,
        "signal_key": signal_key,
        "attribution": attribution,
        "first_received_at": received_at,
    }


async def insert_income_rows(
    session: AsyncSession, rows: Sequence[Mapping[str, Any]]
) -> int:
    """Insert income rows; returns the count of newly inserted rows.

    The caller owns the transaction (``session.commit()``). Existing
    ``(income_type, tran_id)`` pairs count as 0 — re-collecting the same
    provider window is idempotent.
    """
    inserted = 0
    for start in range(0, len(rows), _CHUNK_ROWS):
        chunk = [dict(row) for row in rows[start : start + _CHUNK_ROWS]]
        result = await session.execute(
            insert(BinanceUsdmIncome).values(chunk).on_conflict_do_nothing()
        )
        inserted += int(result.rowcount or 0)
    await session.flush()
    return inserted


def _to_record(row: BinanceUsdmIncome) -> IncomeRecord:
    return IncomeRecord(
        id=row.id,
        tran_id=row.tran_id,
        income_type=row.income_type,
        symbol=row.symbol,
        income=row.income,
        asset=row.asset,
        income_time=row.income_time,
        trade_id=row.trade_id,
        info=row.info,
        signal_key=row.signal_key,
        attribution=row.attribution,
        first_received_at=row.first_received_at,
        created_at=row.created_at,
    )


async def list_income_records(
    session_factory: Callable[[], AsyncSession],
) -> tuple[IncomeRecord, ...]:
    """Read every stored income row, oldest first (SELECT only)."""
    async with session_factory() as db:
        rows = (
            await db.scalars(
                select(BinanceUsdmIncome).order_by(
                    BinanceUsdmIncome.income_time,
                    BinanceUsdmIncome.income_type,
                    BinanceUsdmIncome.tran_id,
                )
            )
        ).all()
    return tuple(_to_record(row) for row in rows)
