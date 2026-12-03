"""Insert-only persistence for market-wide KR daily facts."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.kr_market_daily import (
    KRMarketBreadth,
    KRMarketDepositCredit,
    KRMarketInvestorIntraday,
    KRMarketInvestorNet,
    KRMarketInvestorNetRevision,
)
from app.services.kr_market_daily.revisions import (
    CONFIRMED,
    VALUE_FIELDS,
    KnownValue,
    plan_revisions,
)


async def insert_market_daily(
    session: AsyncSession,
    *,
    breadth: Sequence[Mapping[str, Any]],
    investors: Sequence[Mapping[str, Any]],
    deposits: Sequence[Mapping[str, Any]],
    first_received_at: datetime,
) -> dict[str, int]:
    """Insert source observations once; an existing natural key is immutable."""
    result_counts: dict[str, int] = {}
    for name, model, rows in (
        ("breadth", KRMarketBreadth, breadth),
        ("investors", KRMarketInvestorNet, investors),
        ("deposits", KRMarketDepositCredit, deposits),
    ):
        if not rows:
            result_counts[name] = 0
            continue
        values = [
            {
                **row,
                "first_received_at": row.get("first_received_at", first_received_at),
            }
            for row in rows
        ]
        result = await session.execute(
            insert(model).values(values).on_conflict_do_nothing()
        )
        result_counts[name] = int(result.rowcount or 0)
    await session.flush()
    return result_counts


INTRADAY_INSERT_CHUNK = (
    1000  # 1,000 rows x 16 columns stays under asyncpg's 32,767 binds
)


async def insert_investor_intraday(
    session: AsyncSession, rows: Sequence[Mapping[str, Any]]
) -> int:
    """Insert provisional intraday rows; a provider time stamp is stored once."""
    inserted = 0
    for start in range(0, len(rows), INTRADAY_INSERT_CHUNK):
        chunk = rows[start : start + INTRADAY_INSERT_CHUNK]
        result = await session.execute(
            insert(KRMarketInvestorIntraday)
            .values([dict(row) for row in chunk])
            .on_conflict_do_nothing()
        )
        inserted += int(result.rowcount or 0)
    if rows:
        await session.flush()
    return inserted


async def append_investor_revisions(
    session: AsyncSession,
    *,
    market: str,
    trade_date: date,
    observed: Sequence[Mapping[str, Any]],
    basis: str,
    first_received_at: datetime,
) -> list[dict[str, Any]]:
    """Append revisions of one market's daily investor groups; return what was added.

    The first observation in ``kr_market_investor_net`` is never touched. Runs for the
    same (market, trade_date) are serialised by a transaction advisory lock so that
    ``revision_seq`` stays gap-free.
    """
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"kr_market_investor_revision:{market}:{trade_date.isoformat()}"},
    )
    base_rows = (
        (
            await session.execute(
                select(KRMarketInvestorNet).where(
                    KRMarketInvestorNet.market == market,
                    KRMarketInvestorNet.trade_date == trade_date,
                )
            )
        )
        .scalars()
        .all()
    )
    revision_rows = (
        (
            await session.execute(
                select(KRMarketInvestorNetRevision)
                .where(
                    KRMarketInvestorNetRevision.market == market,
                    KRMarketInvestorNetRevision.trade_date == trade_date,
                )
                .order_by(KRMarketInvestorNetRevision.revision_seq)
            )
        )
        .scalars()
        .all()
    )
    known: dict[str, KnownValue] = {}
    for row in base_rows:
        known[row.investor_code] = KnownValue(
            {field: getattr(row, field) for field in VALUE_FIELDS}, 0, False
        )
    for row in revision_rows:  # ascending seq: the last one is the latest value
        previous = known.get(row.investor_code)
        known[row.investor_code] = KnownValue(
            {field: getattr(row, field) for field in VALUE_FIELDS},
            row.revision_seq,
            row.basis == CONFIRMED or (previous is not None and previous.confirmed),
        )
    planned = plan_revisions(known, observed, basis=basis)
    if planned:
        await session.execute(
            insert(KRMarketInvestorNetRevision)
            .values(
                [
                    {
                        **row,
                        "market": market,
                        "trade_date": trade_date,
                        "first_received_at": first_received_at,
                    }
                    for row in planned
                ]
            )
            .on_conflict_do_nothing()
        )
        await session.flush()
    return planned
