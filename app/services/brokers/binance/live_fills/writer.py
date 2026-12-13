from collections.abc import Sequence
from dataclasses import asdict

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .types import Fill


async def insert_fills(session: AsyncSession, fills: Sequence[Fill]) -> None:
    """Insert a complete symbol result in the caller's transaction."""
    if fills:
        columns = tuple(Fill.__dataclass_fields__)
        values = ", ".join(f":{column}" for column in columns)
        await session.execute(
            text(f"""
                INSERT INTO review.binance_live_fills ({", ".join(columns)})
                VALUES ({values})
                ON CONFLICT (account_fingerprint, product, symbol, trade_id) DO NOTHING
            """),
            [asdict(fill) for fill in fills],
        )
