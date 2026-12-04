"""Short-lived, venue-bound requests shared by the HTTP API and minute collector."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from redis.asyncio import Redis
from redis.exceptions import WatchError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.symbol import to_db_symbol
from app.services.collection_usage import record_minute_request_event
from app.services.market_events.session_calendar import (
    is_trading_session,
    regular_session_bounds,
)
from app.services.research_candles import session_segment as segments

Market = Literal["kr", "us"]
TTL_SECONDS = 3600
_LEASE = timedelta(minutes=10)
_ZONES = {"kr": ZoneInfo("Asia/Seoul"), "us": ZoneInfo("America/New_York")}
_KR_WINDOWS = {
    ("KRX", segments.KRX_REGULAR): (
        segments.KR_REGULAR_OPEN_KST,
        segments.KR_REGULAR_CLOSE_KST,
    ),
    ("KRX", segments.KRX_AFTER): (
        segments.KRX_AFTER_OPEN_KST,
        segments.KRX_AFTER_CLOSE_KST,
    ),
    ("NTX", segments.NXT_PRE): (
        segments.KR_PREMARKET_OPEN_KST,
        segments.KR_PREMARKET_CLOSE_KST,
    ),
    ("NTX", segments.NXT_OVERLAP): (
        segments.NXT_MAIN_OPEN_KST,
        segments.NXT_MAIN_CLOSE_KST,
    ),
    ("NTX", segments.NXT_POST): (segments.NXT_AFTER_OPEN_KST, segments.NXT_CLOSE_KST),
}
_US_SESSIONS = (segments.US_PRE, segments.US_REGULAR, segments.US_POST)


class RequestKey(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    market: Market
    symbol: str = Field(
        min_length=1, max_length=16, pattern=r"^[A-Z0-9]+([./-][A-Z0-9]+)?$"
    )
    venue: Literal["KRX", "NTX", "NASD", "NYSE", "AMEX", "KIS_DAY", "TOSS_INTEGRATED"]
    session: Literal[
        "KRX_REGULAR",
        "KRX_AFTER",
        "NXT_PRE",
        "NXT_OVERLAP",
        "NXT_POST",
        "US_PRE",
        "US_REGULAR",
        "US_POST",
        "US_DAY",
    ]

    @field_validator("symbol")
    @classmethod
    def canonical_symbol(cls, value: str) -> str:
        return to_db_symbol(value)

    @property
    def storage_key(self) -> str:
        return f"research:minute-request:v1:{self.market}:{self.symbol}:{self.venue}:{self.session}"

    def trading_date(self, now: datetime) -> date:
        return now.astimezone(_ZONES[self.market]).date()

    def is_kis_minute_session(self) -> bool:
        if self.market == "kr":
            return (self.venue, self.session) in _KR_WINDOWS
        return self.venue in segments.US_VENUES and self.session in _US_SESSIONS

    def window(self, day: date) -> tuple[datetime, datetime] | None:
        zone = _ZONES[self.market]
        if self.market == "kr":
            if self.venue == "KRX":
                return segments.krx_equity_window(day, self.session)
            hours = _KR_WINDOWS.get((self.venue, self.session))
            if hours is None or not is_trading_session("kr", day):
                return None
            opens, closes = hours
            return (
                datetime.combine(day, opens, zone).astimezone(UTC),
                datetime.combine(day, closes, zone).astimezone(UTC),
            )
        bounds = regular_session_bounds("us", day)
        if bounds is None:
            return None
        opens, closes = bounds
        if self.session == segments.US_PRE:
            return datetime.combine(day, time(4), zone).astimezone(UTC), opens
        if self.session == segments.US_POST:
            return closes, datetime.combine(
                day, segments.US_EXTENDED_CLOSE_ET, zone
            ).astimezone(UTC)
        return bounds


async def supported(db: AsyncSession, key: RequestKey) -> bool:
    if not key.is_kis_minute_session():
        return False
    if key.market == "us":
        exchange = await db.scalar(
            text(
                "SELECT exchange FROM public.us_symbol_universe "
                "WHERE symbol = :symbol AND is_active IS TRUE"
            ),
            {"symbol": key.symbol},
        )
        return exchange == key.venue
    if not re.fullmatch(r"[A-Z0-9]{6}", key.symbol):
        return False
    return bool(
        await db.scalar(
            text(
                "SELECT EXISTS (SELECT 1 FROM public.kr_symbol_universe "
                "WHERE symbol = :symbol AND is_active IS TRUE "
                "AND (NOT :requires_nxt OR nxt_eligible IS TRUE))"
            ),
            {"symbol": key.symbol, "requires_nxt": key.venue == "NTX"},
        )
    )


class RequestStatus(BaseModel):
    key: RequestKey
    request_id: str | None = None
    state: Literal["queued", "collecting", "filled", "unsupported", "expired"]
    first_bar_time: datetime | None = None
    last_bar_time: datetime | None = None


class RequestRecord(RequestStatus):
    requested_at: datetime
    claim: str | None = None
    lease_until: datetime | None = None
    last_attempt_at: datetime | None = None

    @model_validator(mode="before")
    @classmethod
    def keep_legacy_records_readable(cls, value: object) -> object:
        if isinstance(value, dict) and "request_id" not in value and "key" in value:
            value = dict(value)
            key = RequestKey.model_validate(value["key"])
            value["request_id"] = key.storage_key
        elif (
            isinstance(value, dict)
            and value.get("request_id") is None
            and "key" in value
        ):
            value = dict(value)
            value["request_id"] = RequestKey.model_validate(value["key"]).storage_key
        return value

    def status(self) -> RequestStatus:
        return RequestStatus(**self.model_dump())


@dataclass(frozen=True, slots=True)
class RequestSubmission:
    status: RequestStatus
    created: bool


def redis_client() -> Redis:
    return Redis.from_url(
        settings.get_redis_url(),
        decode_responses=True,
        socket_timeout=2,
        socket_connect_timeout=2,
    )


class RequestStore:
    def __init__(self, redis: Redis) -> None:
        self.redis = redis

    async def get(self, key: RequestKey) -> RequestStatus:
        raw = await self.redis.get(key.storage_key)
        if raw is None:
            return RequestStatus(key=key, state="expired")
        return RequestRecord.model_validate_json(raw).status()

    async def _observe_submit(self, record: RequestRecord) -> None:
        await record_minute_request_event(
            self.redis,
            record.key.market,
            record.requested_at.astimezone(UTC),
            "unsupported" if record.state == "unsupported" else "count",
        )

    async def submit(
        self,
        key: RequestKey,
        now: datetime,
        *,
        eligible: bool,
        newest_missing: datetime | None = None,
    ) -> RequestSubmission:
        record = RequestRecord(
            key=key,
            request_id=uuid4().hex,
            requested_at=now,
            state="queued" if eligible else "unsupported",
        )
        while True:
            if await self.redis.set(
                key.storage_key, record.model_dump_json(), nx=True, ex=TTL_SECONDS
            ):
                await self._observe_submit(record)
                return RequestSubmission(record.status(), created=True)
            raw = await self.redis.get(key.storage_key)
            if raw is None:
                continue
            existing = RequestRecord.model_validate_json(raw)
            if (
                eligible
                and existing.state == "filled"
                and existing.last_bar_time is not None
                and newest_missing is not None
                and newest_missing > existing.last_bar_time
            ):
                if await self._replace(existing, record):
                    await self._observe_submit(record)
                    return RequestSubmission(record.status(), created=True)
                continue
            return RequestSubmission(existing.status(), created=False)

    async def pending(self, market: Market, now: datetime) -> list[RequestRecord]:
        pending: dict[str, RequestRecord] = {}
        async for name in self.redis.scan_iter(
            match=f"research:minute-request:v1:{market}:*"
        ):
            raw = await self.redis.get(name)
            if raw is None:
                continue
            record = RequestRecord.model_validate_json(raw)
            ready = record.state == "queued" or (
                record.state == "collecting"
                and record.lease_until is not None
                and record.lease_until <= now
            )
            day = record.key.trading_date(record.requested_at)
            if not ready or day != record.key.trading_date(now):
                continue
            window = record.key.window(day)
            if window is not None and window[0] < now:
                pending[name] = record
        return sorted(
            pending.values(),
            key=lambda record: (
                record.last_attempt_at or record.requested_at,
                record.key.storage_key,
            ),
        )

    async def _replace(self, before: RequestRecord, after: RequestRecord) -> bool:
        name = before.key.storage_key
        async with self.redis.pipeline(transaction=True) as pipe:
            try:
                await pipe.watch(name)
                raw = await pipe.get(name)
                if raw is None or RequestRecord.model_validate_json(raw) != before:
                    return False
                pipe.multi()
                pipe.set(name, after.model_dump_json(), xx=True, keepttl=True)
                result = await pipe.execute()
                return bool(result[0])
            except WatchError:
                return False

    async def claim(self, record: RequestRecord, now: datetime) -> RequestRecord | None:
        claimed = record.model_copy(
            update={
                "state": "collecting",
                "claim": uuid4().hex,
                "lease_until": now + _LEASE,
                "last_attempt_at": now,
            }
        )
        return claimed if await self._replace(record, claimed) else None

    async def finish(
        self,
        claimed: RequestRecord,
        *,
        first: datetime | None = None,
        last: datetime | None = None,
    ) -> None:
        updated = await self._replace(
            claimed,
            claimed.model_copy(
                update={
                    "state": "filled" if first is not None else "queued",
                    "first_bar_time": first,
                    "last_bar_time": last,
                    "claim": None,
                    "lease_until": None,
                }
            ),
        )
        if updated:
            now = datetime.now(UTC)
            await record_minute_request_event(
                self.redis,
                claimed.key.market,
                now,
                "filled" if first is not None else "failed",
                elapsed=now - claimed.requested_at,
            )
