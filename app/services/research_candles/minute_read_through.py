"""Read a bounded equity candle range from one venue and session."""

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

from app.core.config import settings
from app.core.db import AsyncSessionLocal
from app.core.market_data_receipt import is_first_receipt_batch
from app.schemas.research_minute_read import (
    LatestBar,
    LatestMinutes,
    MinuteReadKey,
    MinuteReadStatus,
)
from app.services import kis_p2_active
from app.services.brokers.kis.client import KISClient
from app.services.collection_usage import record_collection_reader_hits
from app.services.market_events.session_calendar import previous_trading_session
from app.services.research_candles import minute_requests as requests
from app.services.research_candles import session_minutes_collector as collector
from app.services.research_candles.session_coverage import RUN_CADENCE
from app.services.research_candles.session_segment import NXT_AFTER_OPEN_KST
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
    "filled": "complete",
    "unsupported": "failed",
    "expired": "failed",
}


@dataclass(frozen=True, slots=True)
class MinuteRead:
    frame: pd.DataFrame
    status: MinuteReadStatus
    latest: LatestMinutes | None = None


async def _rows(
    db: AsyncSession,
    key: requests.RequestKey,
    start: datetime,
    end: datetime,
    *,
    latest: bool = False,
) -> list[dict]:
    table = collector.KR_TABLE if key.market == "kr" else collector.US_TABLE
    venue_column = "venue" if key.market == "kr" else "exchange"
    # Before hk 7625, the KIS NX bars at 15:40–15:59 were labeled UNKNOWN.
    legacy_nxt = key.market == "kr" and key.venue == "NTX" and key.session == "NXT_POST"
    legacy_start = datetime.combine(
        start.astimezone(_ZONES["kr"]).date(), NXT_AFTER_OPEN_KST, _ZONES["kr"]
    )
    result = await db.execute(
        text(f"""
            SELECT time AS time_utc, open, high, low, close, volume, value, source, retrieved_at, batch_id
            FROM {table}_evidence
            WHERE symbol = :symbol AND {venue_column} = :venue
              AND (session_segment = :segment
                   OR (:legacy_nxt AND session_segment = 'UNKNOWN' AND source = 'KIS'
                       AND time >= :legacy_start AND time < :legacy_end))
              AND time >= :start AND time < :end
            ORDER BY time
        """),
        {
            "symbol": key.symbol,
            "venue": key.venue,
            "segment": key.session,
            "legacy_nxt": legacy_nxt,
            "legacy_start": legacy_start,
            "legacy_end": legacy_start + timedelta(minutes=20),
            "start": start,
            "end": end,
        },
    )
    if not latest:
        await record_collection_reader_hits(
            "kr_candles_1m" if key.market == "kr" else "us_candles_1m"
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
    value = grouped["value"].sum(min_count=1)["value"]
    result["value"] = value.where(
        grouped["value"].count()["value"] == grouped.size()["size"]
    )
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
        if historical_date is not None:
            return await kis.inquire_time_dailychartprice(
                key.symbol,
                market=collector.KR_VENUE_MARKET_CODE[key.venue],
                n=200,
                end_date=pd.Timestamp(historical_date),
                end_time=latest_start.astimezone(_ZONES["kr"]).strftime("%H%M%S"),
            )
        return await collector.fetch_kr_request_page(
            kis, key, latest_start=latest_start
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
    latest: bool = False,
    expected_end: datetime | None = None,
) -> MinuteRead:
    wire_key = MinuteReadKey(
        market=key.market, symbol=key.symbol, venue=key.venue, session=key.session
    )
    rows = await _rows(db, key, start, end, latest=latest)
    expected = {
        start + offset * collector.BAR
        for offset in range((min(end, expected_end or end) - start) // collector.BAR)
    }
    missing = expected.difference(row["time_utc"] for row in rows)
    current_day = day == key.trading_date(observed)
    eligible = bool(missing) and (latest or await requests.supported(db, key))
    provider_calls = 0
    provider_error = None
    request_state = None
    request_id = None
    request_created = False
    if eligible:
        await db.rollback()  # Release the read transaction before network calls.
    if (
        current_day
        and settings.RESEARCH_MINUTES_INGEST_ENABLED
        and settings.SESSION_MINUTES_BUDGET_ON_DEMAND > 0
    ):
        try:
            async with requests.redis_client() as redis:
                store = requests.RequestStore(redis)
                existing = await store.get(key)
                if existing.state in {"queued", "collecting"}:
                    queued = requests.RequestSubmission(existing, created=False)
                elif eligible:
                    queued = await store.submit(
                        key, observed, eligible=True, newest_missing=max(missing)
                    )
                else:
                    queued = requests.RequestSubmission(existing, created=False)
            if queued.status.state != "expired":
                request_state = queued.status.state
                request_id = queued.status.request_id
                request_created = queued.created
        except RedisError:
            pass  # Preserve the provider read when the queue is unavailable.
    if (
        eligible
        and not (request_state in {"queued", "collecting"} and not request_created)
        and (max(missing) - min(missing)) // collector.BAR < 200
        and not await kis_p2_active.pilot_active()
    ):
        provider_calls = 1
        try:
            frame = await _fetch_page(key, max(missing), None if current_day else day)
        except Exception as exc:
            provider_error = type(exc).__name__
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
            stamp = received.strftime("%Y%m%dT%H%M%SZ")
            if request_id:
                batch_id = f"ondemand-{request_id}-{stamp}"
            elif not current_day:
                batch_id = f"backfill-readthrough-{key.market}-{stamp}"
            else:
                batch_id = f"readthrough-{key.market}-{stamp}"
            await collector.SqlMinuteWriter(db, key.market).insert(
                bars,
                batch_id=batch_id,
                retrieved_at=received,
            )
            rows = await _rows(db, key, start, end, latest=latest)
            missing = expected.difference(row["time_utc"] for row in rows)

    providers = sorted({row["source"] for row in rows})
    status = MinuteReadStatus(
        state="complete" if not missing else "failed",
        key=wire_key,
        missing_minutes=len(missing),
        providers=providers,
    )
    if request_state is not None:
        status = MinuteReadStatus(
            state=_STATES[request_state],
            key=wire_key,
            request_id=request_id,
            missing_minutes=len(missing),
            providers=providers,
        )
    if latest:
        return MinuteRead(
            pd.DataFrame(),
            status,
            LatestMinutes(
                status="provider_error"
                if provider_error
                else "partial"
                if missing
                else "ok",
                error_class=provider_error,
                state="partial" if missing else "complete",
                bars=[
                    LatestBar(
                        market_time=row["time_utc"],
                        first_received_at=(
                            row["retrieved_at"]
                            if is_first_receipt_batch(row.get("batch_id"))
                            else None
                        ),
                        **{
                            name: row[name]
                            for name in (
                                "open",
                                "high",
                                "low",
                                "close",
                                "volume",
                                "value",
                                "source",
                            )
                        },
                    )
                    for row in rows
                ],
                missing_minutes=len(missing),
                remaining_start=min(missing) if missing else None,
                remaining_end=max(missing) + collector.BAR if missing else None,
                request_id=request_id or status.request_id,
                request_state=request_state,
                provider_calls=provider_calls,
            ),
        )
    return MinuteRead(_frame(rows, key, minutes), status)


async def read_latest_minutes(
    db: AsyncSession,
    key: requests.RequestKey,
    *,
    count: int,
    observed: datetime,
    window: tuple[datetime, datetime],
) -> LatestMinutes:
    opens, closes = window
    # Include current and collector-lag minutes in the read horizon. Only gaps
    # inside the latest completed collector coverage are due for read-through.
    horizon_end = max(
        opens,
        min(closes, observed.replace(second=0, microsecond=0) + collector.BAR),
    )
    latest_complete_end = max(
        opens,
        min(
            horizon_end,
            (observed - collector.CLOSE_GRACE).replace(second=0, microsecond=0),
        ),
    )
    cadence_minutes = int(RUN_CADENCE.total_seconds() // 60)
    run_start = observed
    run_start = run_start.replace(
        minute=run_start.minute - run_start.minute % cadence_minutes,
        second=0,
        microsecond=0,
    )
    collector_expected_end = max(
        opens,
        min(
            latest_complete_end,
            (run_start - collector.CLOSE_GRACE).replace(second=0, microsecond=0),
        ),
    )
    start = max(opens, latest_complete_end - count * collector.BAR)
    pending_minutes = max(0, (horizon_end - collector_expected_end) // collector.BAR)
    result = await _read_range(
        db,
        key,
        day=key.trading_date(observed),
        start=start,
        end=horizon_end,
        observed=observed,
        minutes=1,
        latest=True,
        expected_end=collector_expected_end,
    )
    assert result.latest is not None
    return result.latest.model_copy(update={"pending_minutes": pending_minutes})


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
            symbol = symbol.strip().upper()
            if symbol.isdigit():
                symbol = symbol.zfill(6)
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
                if window is None or window[0] > as_of:
                    continue
                opens, closes = window
                end = max(opens, min(closes, last_start + collector.BAR))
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
