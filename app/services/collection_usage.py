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


async def record_collection_reader_hits(*collections: str) -> None:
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
        await pipe.execute()

    try:
        await asyncio.wait_for(write(), timeout=_COUNTER_TIMEOUT_SECONDS)
    except Exception as exc:  # telemetry must never break a data read
        logger.debug("collection usage counter unavailable: %s", type(exc).__name__)
