"""Fail-open Redis counters for reads of collected research data."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from app.core.config import settings

logger = logging.getLogger(__name__)
_KST = ZoneInfo("Asia/Seoul")
_redis_client = None
_COUNTER_TIMEOUT_SECONDS = 0.2


def reader_counter_key(collection: str, day: str) -> str:
    """Return the stable daily reader counter key."""
    return f"auto_trader:collection_usage:reader:{collection}:{day}"


def reader_last_hit_key(collection: str) -> str:
    """Return the key holding the most recent reader timestamp."""
    return f"auto_trader:collection_usage:last_hit:{collection}"


async def _get_redis_client():
    global _redis_client
    if _redis_client is None:
        import redis.asyncio as redis

        _redis_client = redis.from_url(
            settings.get_redis_url(),
            socket_timeout=settings.redis_socket_timeout,
            socket_connect_timeout=settings.redis_socket_connect_timeout,
            decode_responses=True,
        )
    return _redis_client


def kind_last_hit_key(kind: str, collection: str) -> str:
    return f"auto_trader:collection_usage:last_hit:{kind}:{collection}"


async def collection_usage_get(key: str) -> str | None:
    async with asyncio.timeout(_COUNTER_TIMEOUT_SECONDS):
        return await (await _get_redis_client()).get(key)


async def record_collection_reader_hits(
    *collections: str, kind: str | None = None
) -> None:
    """Increment daily counters and update last-hit times without affecting reads."""
    names = tuple(dict.fromkeys(collections))
    if not names:
        return
    now = datetime.now(_KST)
    day = now.date().isoformat()
    timestamp = now.isoformat(timespec="seconds")

    async def write() -> None:
        client = await _get_redis_client()
        pipe = client.pipeline(transaction=False)
        for collection in names:
            pipe.incr(reader_counter_key(collection, day))
            pipe.expire(
                reader_counter_key(collection, day),
                int(timedelta(days=14).total_seconds()),
            )
            pipe.set(reader_last_hit_key(collection), timestamp, ex=30 * 86400)
            if kind is not None:
                pipe.set(kind_last_hit_key(kind, collection), timestamp, ex=30 * 86400)
        await pipe.execute()

    try:
        await asyncio.wait_for(write(), timeout=_COUNTER_TIMEOUT_SECONDS)
    except Exception as exc:  # telemetry must never break a data read
        logger.debug("collection usage counter unavailable: %s", type(exc).__name__)


def minute_request_stats_key(market: str, day: str) -> str:
    return f"auto_trader:collection_usage:minute_requests:v1:{market}:{day}"


# Store one bounded histogram per market/day so the status reader only needs GET.
# Bound elapsed time by the one-hour request lifetime, in 5-second buckets.
_REQUEST_STATS = """
local raw = redis.call('GET', KEYS[1])
local data = {count=0, filled=0, failed=0, latency={}}
if raw then data = cjson.decode(raw) end
local event = ARGV[1]
if event == 'unsupported' then
    data.count = data.count + 1
    data.failed = data.failed + 1
else
    data[event] = data[event] + 1
end
if event == 'filled' then
    local bucket = ARGV[2]
    data.latency[bucket] = (data.latency[bucket] or 0) + 1
end
redis.call('SET', KEYS[1], cjson.encode(data), 'EX', 172800)
"""


async def record_minute_request_event(
    client, market: str, now: datetime, event: str, *, elapsed: timedelta = timedelta()
) -> None:
    if not settings.COLLECTION_STATUS_ENABLED:
        return
    bucket = min(720, max(0, -(-elapsed // timedelta(seconds=5)))) * 5000
    key = minute_request_stats_key(market, now.date().isoformat())
    try:
        async with asyncio.timeout(_COUNTER_TIMEOUT_SECONDS):
            await client.eval(_REQUEST_STATS, 1, key, event, str(bucket))
    except Exception as exc:  # telemetry must never alter the request state
        logger.debug("collection request stats unavailable: %s", type(exc).__name__)
