from collections.abc import Sequence
from dataclasses import asdict

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .types import Fill

_COLUMNS = tuple(Fill.__dataclass_fields__)
_VALUES = ", ".join(f":{column}" for column in _COLUMNS)
_INSERT = f"""
    INSERT INTO review.binance_live_fills ({", ".join(_COLUMNS)})
    VALUES ({_VALUES})
    ON CONFLICT (account_fingerprint, product, symbol, trade_id) DO NOTHING
"""


async def insert_fills(session: AsyncSession, fills: Sequence[Fill]) -> None:
    """Insert a complete symbol result in the caller's transaction."""
    if fills:
        await session.execute(text(_INSERT), [asdict(fill) for fill in fills])


async def insert_fill(session: AsyncSession, fill: Fill) -> bool:
    """Report whether a single row was inserted, including on concurrent replay."""
    return await session.scalar(text(_INSERT + " RETURNING 1"), asdict(fill)) == 1


async def fill_exists(session: AsyncSession, fill: Fill) -> bool:
    """Check for a replay before consulting the current P4 journal."""
    return bool(
        await session.scalar(
            text("""
                SELECT EXISTS (
                    SELECT 1 FROM review.binance_live_fills
                    WHERE account_fingerprint = :account_fingerprint
                      AND product = :product AND symbol = :symbol AND trade_id = :trade_id
                )
            """),
            {
                "account_fingerprint": fill.account_fingerprint,
                "product": fill.product,
                "symbol": fill.symbol,
                "trade_id": fill.trade_id,
            },
        )
    )
