"""Read a bounded equity candle range from one research venue and session."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

import pandas as pd
from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import AsyncSessionLocal
from app.schemas.research_minute_read import MinuteReadKey, MinuteReadStatus
from app.services.brokers.kis.client import KISClient
from app.services.market_events.session_calendar import previous_trading_session
from app.services.research_candles import minute_requests as requests
from app.services.research_candles import session_minutes_collector as collector
from app.services.us_symbol_universe_service import get_us_exchange_by_symbol

logger = logging.getLogger(__name__)

PERIOD_MINUTES = {"1m": 1, "5m": 5, "15m": 15, "30m": 30}
_ZONES = {"kr": ZoneInfo("Asia/Seoul"), "us": ZoneInfo("America/New_York")}
_SESSIONS = {
    "KRX": ("KRX_REGULAR", "KRX_AFTER"),
    "NTX": ("NXT_PRE", "NXT_OVERLAP", "NXT_POST"),
    "US": ("US_PRE", "US_REGULAR", "US_POST"),
}
_STATES = {
    "queued": "accepted",
    "collecting": "running",
    "unsupported": "failed",
    "expired": "failed",
    # hk 8113 can reach the session start despite sparse provider bars.
    "filled": "failed",
}


@dataclass(frozen=True, slots=True)
class MinuteRead:
    frame: pd.DataFrame
    status: MinuteReadStatus


async def _rows(
    db: AsyncSession, key: requests.RequestKey, start: datetime, end: datetime
) -> list[dict]:
    table = collector.KR_TABLE if key.market == "kr" else collector.US_TABLE
    result = await db.execute(
        text(f"""
            SELECT time_utc, open, high, low, close, volume, value
            FROM {table}
            WHERE symbol = :symbol AND venue = :venue AND session_segment = :segment
              AND time_utc >= :start AND time_utc < :end
            ORDER BY time_utc
        """),
        {
            "symbol": key.symbol,
            "venue": key.venue,
            "segment": key.session,
            "start": start,
            "end": end,
        },
    )
    return [dict(row) for row in result.mappings()]


def _frame(rows: list[dict], key: requests.RequestKey, minutes: int) -> pd.DataFrame:
    if not rows:
        return pd.DataFrame()
    frame = pd.DataFrame(rows)
    for name in ("open", "high", "low", "close", "volume", "value"):
        frame[name] = pd.to_numeric(frame[name])
    zone = _ZONES[key.market]
    frame["datetime"] = frame.pop("time_utc").dt.tz_convert(zone).dt.tz_localize(None)
    frame["datetime"] = frame["datetime"].dt.floor(f"{minutes}min")
    grouped = frame.groupby("datetime", as_index=False)
    result = grouped.agg(
        open=("open", "first"),
        high=("high", "max"),
        low=("low", "min"),
        close=("close", "last"),
        volume=("volume", "sum"),
    )
    result["value"] = grouped["value"].sum(min_count=1)["value"]
    result["date"] = result["datetime"].dt.date
    result["time"] = result["datetime"].dt.time
    if key.market == "kr":
        result["venues"] = [[key.venue] for _ in range(len(result))]
        result["session"] = {
            "KRX_REGULAR": "REGULAR",
            "KRX_AFTER": "AFTER_MARKET",
            "NXT_PRE": "PRE_MARKET",
            "NXT_OVERLAP": "REGULAR",
            "NXT_POST": "AFTER_MARKET",
        }[key.session]
    else:
        result["session"] = {
            "US_PRE": "premarket",
            "US_REGULAR": "regular",
            "US_POST": "afterhours",
        }[key.session]
    return result


async def _fetch_page(
    key: requests.RequestKey, latest_start: datetime, historical_date: date | None
) -> pd.DataFrame:
    kis = KISClient()
    if key.market == "kr":
        return await collector.fetch_kr_request_page(
            kis, key, latest_start=latest_start, historical_date=historical_date
        )
    page = await kis.inquire_overseas_minute_chart(
        key.symbol,
        exchange_code=key.venue,
        n=120,
        keyb=latest_start.astimezone(_ZONES["us"]).strftime("%Y%m%d%H%M%S"),
    )
    return page.frame


async def _read_range(
    db: AsyncSession,
    key: requests.RequestKey,
    *,
    day: date,
    start: datetime,
    end: datetime,
    observed: datetime,
    minutes: int,
) -> MinuteRead:
    wire_key = MinuteReadKey(
        market=key.market, symbol=key.symbol, venue=key.venue, session=key.session
    )
    rows = await _rows(db, key, start, end)
    expected = {
        start + offset * collector.BAR
        for offset in range((end - start) // collector.BAR)
    }
    missing = expected.difference(row["time_utc"] for row in rows)
    if not missing:
        return MinuteRead(
            _frame(rows, key, minutes), MinuteReadStatus(state="complete", key=wire_key)
        )

    current_day = day == key.trading_date(observed)
    eligible = await requests.supported(db, key)
    if eligible and (max(missing) - min(missing)) // collector.BAR < 200:
        await db.rollback()  # Release the read transaction before the network call.
        try:
            frame = await _fetch_page(key, max(missing), None if current_day else day)
        except Exception as exc:
            logger.warning(
                "minute read-through page failed market=%s venue=%s error=%s",
                key.market,
                key.venue,
                type(exc).__name__,
            )
            frame = pd.DataFrame()
        received = datetime.now(UTC)
        parsed = collector.bars_from_frame(
            frame,
            market=key.market,
            symbol=key.symbol,
            venue=key.venue,
            observed_before=observed,
        )
        bars = [
            bar
            for bar in parsed.bars
            if bar.session_date == day
            and bar.session_segment == key.session
            and start <= bar.time_utc < end
        ]
        if bars:
            await collector.SqlMinuteWriter(db, key.market).insert(
                bars,
                batch_id=collector.new_batch_id(key.market, received),
                retrieved_at=received,
            )
            rows = await _rows(db, key, start, end)
            missing = expected.difference(row["time_utc"] for row in rows)

    status = MinuteReadStatus(
        state="complete" if not missing else "failed",
        key=wire_key,
        missing_minutes=len(missing),
    )
    if current_day and eligible and missing:
        try:
            async with requests.redis_client() as redis:
                queued = await requests.RequestStore(redis).submit(
                    key, observed, eligible=True
                )
        except RedisError:
            pass  # Preserve the partial stored range even when queueing fails.
        else:
            status = MinuteReadStatus(
                state=_STATES[queued.state],
                key=wire_key,
                request_id=key.storage_key,
                missing_minutes=len(missing),
            )
    return MinuteRead(_frame(rows, key, minutes), status)


async def read_minute_chart(
    *,
    market: requests.Market,
    symbol: str,
    period: str,
    count: int,
    cutoff: datetime | None = None,
    venue: Literal["KRX", "NTX"] | None = None,
    now: datetime | None = None,
) -> MinuteRead:
    """Resolve the most recent started session for a venue, then fill its range."""
    observed = now or datetime.now(UTC)
    zone = _ZONES[market]
    if cutoff is not None and cutoff.tzinfo is None:
        cutoff = cutoff.replace(tzinfo=zone)
    as_of = min(cutoff or observed, observed).astimezone(UTC)
    last_closed = (observed - collector.CLOSE_GRACE - collector.BAR).replace(
        second=0, microsecond=0
    )
    last_start = min(last_closed, as_of.replace(second=0, microsecond=0))
    day = as_of.astimezone(zone).date()
    minutes = PERIOD_MINUTES[period]

    async with AsyncSessionLocal() as db:
        if market == "kr":
            selected = venue or "KRX"
            sessions = _SESSIONS[selected]
        else:
            if venue is not None:
                raise ValueError("KR venue selector is not valid for US equity")
            selected = await get_us_exchange_by_symbol(symbol, db=db)
            if selected not in {"NASD", "NYSE", "AMEX"}:
                return MinuteRead(pd.DataFrame(), MinuteReadStatus(state="failed"))
            sessions = _SESSIONS["US"]

        keys = [
            requests.RequestKey.model_validate(
                {
                    "market": market,
                    "symbol": symbol,
                    "venue": selected,
                    "session": session,
                }
            )
            for session in reversed(sessions)
        ]
        previous = previous_trading_session(market, day)
        for session_day in (day, previous):
            if session_day is None:
                continue
            for key in keys:
                window = key.window(session_day)
                if window is None or window[0] > last_start:
                    continue
                opens, closes = window
                end = min(closes, last_start + collector.BAR)
                last_bucket = (
                    pd.Timestamp(end - collector.BAR)
                    .tz_convert(zone)
                    .floor(f"{minutes}min")
                    .to_pydatetime()
                )
                start = max(
                    opens,
                    last_bucket.astimezone(UTC)
                    - timedelta(minutes=(count - 1) * minutes),
                )
                return await _read_range(
                    db,
                    key,
                    day=session_day,
                    start=start,
                    end=end,
                    observed=observed,
                    minutes=minutes,
                )
    return MinuteRead(pd.DataFrame(), MinuteReadStatus(state="failed"))
