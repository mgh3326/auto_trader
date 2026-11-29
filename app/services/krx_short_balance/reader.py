"""Read the KRX short balance a decision could have seen (hk 7347).

A row is visible only when ``available_at <= decision_time``. The filter is part of
the SQL statement, so a future-available row is never fetched and then discarded in
Python. Values are exact decimal strings. Read-only: SELECT only.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import Select, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.krx_short_balance import KrxShortBalanceDaily


@dataclass(frozen=True)
class VisibleShortBalance:
    trade_date: date
    market: str
    symbol: str
    available_at: datetime
    balance_quantity: str
    listed_shares: str
    balance_amount: str
    market_cap: str
    balance_ratio_pct: str


def _plain(value: Decimal) -> str:
    return format(value.normalize(), "f")


def visible_balance_statement(symbol: str, decision_time: datetime) -> Select:
    """Latest trade-date row for ``symbol`` that was available at ``decision_time``."""
    if decision_time.tzinfo is None or decision_time.utcoffset() is None:
        raise ValueError("decision_time must be timezone-aware")
    return (
        select(KrxShortBalanceDaily)
        .where(
            KrxShortBalanceDaily.symbol == symbol,
            KrxShortBalanceDaily.available_at <= decision_time,
        )
        .order_by(KrxShortBalanceDaily.trade_date.desc(), KrxShortBalanceDaily.market)
        .limit(1)
    )


async def read_visible_balance(
    session: AsyncSession, symbol: str, decision_time: datetime
) -> VisibleShortBalance | None:
    """None when no row is visible yet; never a zero for an unknown balance."""
    row = (
        await session.execute(visible_balance_statement(symbol, decision_time))
    ).scalar_one_or_none()
    if row is None:
        return None
    return VisibleShortBalance(
        trade_date=row.trade_date,
        market=row.market,
        symbol=row.symbol,
        available_at=row.available_at,
        balance_quantity=_plain(row.balance_quantity),
        listed_shares=_plain(row.listed_shares),
        balance_amount=_plain(row.balance_amount),
        market_cap=_plain(row.market_cap),
        balance_ratio_pct=_plain(row.balance_ratio_pct),
    )
