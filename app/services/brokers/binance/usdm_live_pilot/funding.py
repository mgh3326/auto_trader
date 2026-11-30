"""Check whether a P4 funding boundary needs newer signed income evidence."""

from datetime import datetime

import httpx

_TIMEOUT_SECONDS = 5.0


async def p4_funding_covered(symbol: str, through: datetime | None) -> bool:
    """A public funding boundary after the private income snapshot needs a refresh."""
    if through is None:
        return False
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
            response = await client.get(
                "https://fapi.binance.com/fapi/v1/fundingRate",
                params={
                    "symbol": symbol,
                    "startTime": int(through.timestamp() * 1000) + 1,
                    "limit": 1,
                },
            )
            response.raise_for_status()
            return response.json() == []
    except Exception:
        return False
