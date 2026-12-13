from datetime import datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .types import Fill, Origin, Product


async def list_fills(
    session: AsyncSession,
    product: Product | None = None,
    symbol: str | None = None,
    since: datetime | None = None,
    origin: Origin | None = None,
) -> list[Fill]:
    """Read append-only fill evidence in ascending exchange time."""
    filters = {
        "product = :product": ("product", product),
        "symbol = :symbol": ("symbol", symbol),
        "trade_time >= :since": ("since", since),
        "origin = :origin": ("origin", origin),
    }
    where = " AND ".join(
        sql for sql, (_, value) in filters.items() if value is not None
    )
    params = {key: value for key, value in filters.values() if value is not None}
    columns = ", ".join(Fill.__dataclass_fields__)
    query = f"SELECT {columns} FROM review.binance_live_fills"
    if where:
        query += f" WHERE {where}"
    query += " ORDER BY trade_time, id"
    rows = await session.execute(text(query), params)
    return [Fill(**row) for row in rows.mappings()]
