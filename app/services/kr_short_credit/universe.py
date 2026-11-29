"""Active KOSPI/KOSDAQ common stocks from kr_symbol_universe (hk 7288). SELECT only."""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.symbol import KR_SHORT_CODE
from app.models.kr_symbol_universe import KRSymbolUniverse

COMMON_MARKETS = ("KOSPI", "KOSDAQ")


async def load_active_common_stock_symbols(session: AsyncSession) -> list[str]:
    """Sorted 6-character KR codes of active common stocks (security_type STOCK)."""
    result = await session.execute(
        select(KRSymbolUniverse.symbol)
        .where(
            KRSymbolUniverse.is_active.is_(True),
            KRSymbolUniverse.exchange.in_(COMMON_MARKETS),
            func.upper(func.trim(KRSymbolUniverse.security_type)) == "STOCK",
        )
        .order_by(KRSymbolUniverse.symbol)
    )
    return [
        symbol for symbol in result.scalars().all() if KR_SHORT_CODE.fullmatch(symbol)
    ]
