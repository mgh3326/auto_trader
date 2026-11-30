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


async def _official_close(
    session, market: str, symbol: str, now: datetime
) -> Decimal | None:
    from app.services.strategy_sleeves.marks import latest_close_marks

    if session is None:
        return None
    async with session.begin_nested():
        closes = await latest_close_marks(session, market, [symbol], now)
    return closes.get(symbol)


async def kis_kr_mark(
    symbol: str, kis_client: Any | None, *, session=None
) -> Decimal | None:
    """Use the live book during KR windows and the verified close while closed."""
    from app.services.daily_loss_monitor.accounts import ACCOUNTS
    from app.services.daily_loss_monitor.marks import trading_windows

    try:
        now = datetime.now(ZoneInfo("Asia/Seoul"))
        windows = trading_windows(ACCOUNTS["kis_live_kr"], now.date())
        active = next(
            ((opens, closes) for opens, closes in windows if opens <= now < closes),
            None,
        )
        if active is None:
            return await _official_close(session, "equity_kr", symbol, now)
        if kis_client is None:
            return None
        venue = (
            "NX" if (active[0].hour, active[0].minute) in {(8, 0), (15, 40)} else "J"
        )
        book, extra = await kis_client.inquire_orderbook_snapshot(symbol, market=venue)
        if not _fresh_korean_quote(
            book.get("stck_bsop_date") or (extra or {}).get("stck_bsop_date"),
            book.get("aspr_acpt_hour"),
        ):
            return None
        return _decimal(book["bidp1"])
    except Exception:
        return None


async def kis_us_mark(
    symbol: str, exchange: str, client: Any | None, *, session=None
) -> Decimal | None:
    """Use day-market quotes in their window and a verified close when closed."""
    try:
        from app.services.brokers.kis.overseas_daytime import OverseasDaytimeClient
        from app.services.daily_loss_monitor.accounts import ACCOUNTS
        from app.services.daily_loss_monitor.marks import trading_windows
        from app.services.daily_loss_monitor.rules import QUOTE_MAX_AGE
        from app.services.kis_us_daymarket_pilot.session import current_window

        now = datetime.now(ZoneInfo("Asia/Seoul"))
        window = await current_window(now)
        if window is None or not window.opens <= now < window.closes:
            local = now.astimezone(ZoneInfo("America/New_York"))
            windows = trading_windows(ACCOUNTS["kis_live_us"], local.date())
            if not any(opens <= local < closes for opens, closes in windows):
                return await _official_close(session, "equity_us", symbol, now)
            if client is None:
                return None
            quote = (await client.inquire_overseas_price(symbol, exchange)).iloc[0]
            asof = datetime.fromisoformat(quote["quote_asof"])
            if not timedelta(0) <= now - asof <= QUOTE_MAX_AGE:
                return None
            return _decimal(quote["close"])
        if client is None:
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
