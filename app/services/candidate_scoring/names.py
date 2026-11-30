"""Current catalog labels for the HTTP board. Labels are display metadata."""

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.candidate_scoring.policy import Market

_NAME_QUERIES = {
    "kr": "SELECT symbol, name FROM public.kr_symbol_universe WHERE symbol IN :symbols",
    "us": """
        SELECT symbol, coalesce(nullif(btrim(name_en), ''), name_kr) AS name
        FROM public.us_symbol_universe WHERE symbol IN :symbols
    """,
    "upbit": """
        SELECT market AS symbol, korean_name AS name FROM public.upbit_symbol_universe
        WHERE market IN :symbols
    """,
    "binance": """
        SELECT venue_symbol AS symbol, base_asset AS name FROM public.crypto_instruments
        WHERE venue = 'binance' AND product = 'usdm_futures' AND quote_asset = 'USDT'
          AND venue_symbol IN :symbols
    """,
}


async def read_names(
    db: AsyncSession, market: Market, symbols: set[str]
) -> dict[str, str]:
    if not symbols:
        return {}
    query = text(_NAME_QUERIES[market]).bindparams(bindparam("symbols", expanding=True))
    rows = (await db.execute(query, {"symbols": sorted(symbols)})).mappings()
    names: dict[str, str] = {}
    for row in rows:
        name = (row["name"] or "").strip()
        if name:
            names[row["symbol"]] = name
    return names
