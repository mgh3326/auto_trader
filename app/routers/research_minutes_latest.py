"""Machine-token latest prices for one equity venue and session."""

from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Query
from pydantic import ValidationError

from app.core.db import AsyncSessionLocal
from app.mcp_server.tooling.market_data_quotes import (
    _fetch_us_minute_last_trade,
    _fetch_us_quote_from_kis,
    _fetch_venue_last_trade,
    _parse_price_as_of,
)
from app.schemas.research_minute_read import (
    LatestMinutes,
    LatestQuote,
    LatestResearchRead,
    LatestStatus,
    MinuteReadKey,
)
from app.services import kis_p2_active
from app.services.research_candles import minute_requests
from app.services.research_candles.minute_read_through import read_latest_minutes
from app.services.research_candles.session_minutes_collector import KR_VENUE_MARKET_CODE

router = APIRouter(prefix="/trading", tags=["research-minutes-latest"])


def _closed(
    key: MinuteReadKey, observed: datetime, status: LatestStatus
) -> LatestResearchRead:
    return LatestResearchRead(
        key=key,
        read_at=observed,
        quote=LatestQuote(status=status),
        minute_read=LatestMinutes(status=status),
        provider_calls=0,
    )


async def _quote(
    key: minute_requests.RequestKey, opens: datetime, closes: datetime
) -> LatestQuote:
    if await kis_p2_active.pilot_active():
        return LatestQuote(status="partial")
    calls = 1
    try:
        if key.market == "kr":
            trade = await _fetch_venue_last_trade(
                key.symbol,
                venue=key.venue,
                kis_market_code=KR_VENUE_MARKET_CODE[key.venue],
                window=(opens, closes),
            )
            received = datetime.now(UTC)
            if trade is None:
                return LatestQuote(status="partial", provider_calls=calls)
            price, at, source = trade.price, trade.traded_at, "kis_minute_last_trade"
        else:
            quote = await _fetch_us_quote_from_kis(key.symbol, exchange_code=key.venue)
            received = datetime.now(UTC)
            if quote is None:
                return LatestQuote(status="confirmed_no_data", provider_calls=calls)
            price, at, source = (
                quote["price"],
                _parse_price_as_of(quote.get("quote_asof")),
                quote["source"],
            )
            if at is None and not await kis_p2_active.pilot_active():
                calls += 1
                trade = await _fetch_us_minute_last_trade(
                    key.symbol, key.venue, (opens, closes)
                )
                received = datetime.now(UTC)
                if trade is not None:
                    price, at, source = (
                        trade.price,
                        trade.traded_at,
                        "kis_overseas_minute_last_trade",
                    )
        if at is None or not opens <= at < closes or at > received:
            return LatestQuote(status="partial", provider_calls=calls)
        if not Decimal(str(price)).is_finite():
            raise ValueError("non-finite quote price")
        return LatestQuote(
            status="ok",
            price=Decimal(str(price)),
            market_time=at.astimezone(UTC),
            source=source,
            first_received_at=received,
            provider_calls=calls,
        )
    except Exception as exc:
        return LatestQuote(
            status="provider_error",
            error_class=type(exc).__name__,
            provider_calls=calls,
        )


@router.get("/api/research-minutes/latest")
async def get_latest_research_minutes(
    market: Literal["kr", "us"],
    symbol: Annotated[str, Query(min_length=1, max_length=16)],
    venue: Annotated[str, Query(min_length=1, max_length=32)],
    session: Annotated[str, Query(min_length=1, max_length=32)],
    minutes: Annotated[int, Query(ge=1, le=200)] = 30,
) -> LatestResearchRead:
    # AuthMiddleware validates this prefix before route dispatch.
    observed = datetime.now(UTC)
    symbol = symbol.strip().upper()
    if market == "kr" and symbol.isdigit():
        symbol = symbol.zfill(6)
    venue = venue.strip().upper()
    if market == "kr" and venue == "NXT":
        venue = "NTX"
    wire_key = MinuteReadKey(
        market=market, symbol=symbol, venue=venue, session=session.strip().upper()
    )
    try:
        key = minute_requests.RequestKey.model_validate(wire_key)
    except ValidationError:
        return _closed(wire_key, observed, "unsupported")

    if not key.is_kis_minute_session():
        return _closed(wire_key, observed, "unsupported")
    window = key.window(key.trading_date(observed))
    if window is None or not window[0] <= observed < window[1]:
        return _closed(wire_key, observed, "session_closed")

    async with AsyncSessionLocal() as db:
        if not await minute_requests.supported(db, key):
            return _closed(key.model_dump(), observed, "unsupported")
        minute_read = await read_latest_minutes(
            db, key, count=minutes, observed=observed, window=window
        )
    quote = await _quote(key, *window)
    return LatestResearchRead(
        key=key.model_dump(),
        read_at=datetime.now(UTC),
        quote=quote,
        minute_read=minute_read,
        provider_calls=quote.provider_calls + minute_read.provider_calls,
    )
