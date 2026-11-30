"""Mark fetchers for the global-loss combiner (hk 7441).

Every fetcher returns ``Decimal | None`` — ``None`` means unreadable, and the
combiner treats it as unknown → limit reached (fail closed). Public fetchers
use short timeouts and parse to ``Decimal``; KIS marks need an injected
client because they require credentials — without one they are ``None``.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import httpx

_TIMEOUT_SECONDS = 5.0


def _decimal(value: Any) -> Decimal | None:
    try:
        result = Decimal(str(value))
    except Exception:
        return None
    return result if result.is_finite() and result > 0 else None


async def bithumb_mark(market: str) -> Decimal | None:
    """Last trade price for a Bithumb market (e.g. ``KRW-BTC``)."""
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
            response = await client.get(
                "https://api.bithumb.com/v1/ticker", params={"markets": market}
            )
            response.raise_for_status()
            body = response.json()
        (quote,) = body
        return _decimal(quote["trade_price"]) if quote["market"] == market else None
    except Exception:
        return None


async def binance_usdm_mark(symbol: str) -> Decimal | None:
    """USD-M mark price (e.g. ``BTCUSDT``) — public endpoint."""
    try:
        async with httpx.AsyncClient(timeout=_TIMEOUT_SECONDS) as client:
            response = await client.get(
                "https://fapi.binance.com/fapi/v1/premiumIndex",
                params={"symbol": symbol},
            )
            response.raise_for_status()
            return _decimal(response.json().get("markPrice"))
    except Exception:
        return None


def _fresh_korean_quote(date: str | None, clock: str | None) -> bool:
    if date is None or clock is None or len(date) != 8 or len(clock) != 6:
        return False
    kst = ZoneInfo("Asia/Seoul")
    observed = datetime.strptime(date + clock, "%Y%m%d%H%M%S").replace(tzinfo=kst)
    return timedelta(0) <= datetime.now(kst) - observed <= timedelta(seconds=5)


async def kis_kr_mark(symbol: str, kis_client: Any | None) -> Decimal | None:
    """KIS domestic current price; ``None`` without a client (fail closed)."""
    if kis_client is None:
        return None
    try:
        quote = await kis_client.inquire_price_raw_evidence(symbol, market="UN")
        if quote["stck_shrn_iscd"] == symbol and _fresh_korean_quote(
            quote.get("stck_bsop_date"), quote.get("stck_cntg_hour")
        ):
            return _decimal(quote["stck_prpr"])
        return None
    except Exception:
        return None


async def kis_us_mark(symbol: str, exchange: str, client: Any | None) -> Decimal | None:
    """KIS overseas current price; ``None`` without a client (fail closed)."""
    if client is None:
        return None
    try:
        from app.services.brokers.kis.overseas_daytime import OverseasDaytimeClient
        from app.services.kis_us_daymarket_pilot.session import current_window

        now = datetime.now(ZoneInfo("Asia/Seoul"))
        window = await current_window(now)
        if window is None or not window.opens <= now < window.closes:
            return None
        book = await OverseasDaytimeClient(client).asking_price(
            symbol=symbol, exchange_code=exchange
        )
        if not _fresh_korean_quote(book.korean_date, book.korean_time):
            return None
        if not 0 < book.bid <= book.ask or min(book.bid_size, book.ask_size) < 1:
            return None
        return book.bid
    except Exception:
        return None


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
