"""Shared cross-process flag for the KIS P2 pilot's active window (hk 7436).

KIS meters API calls per app key across *all* TRs and *all* processes, so the
manual P2 runner shares one per-second quota with the Dagu collectors. The
runner refreshes :data:`PILOT_ACTIVE_KEY` (TTL) each loop iteration while it
is live; collectors that check the flag pace their own KIS reads so the
pilot's order POST keeps headroom.

Both helpers degrade open: an unreachable Redis leaves the flag unset (no
pacing) and a failed mark logs a warning.
"""

import asyncio
import logging

import redis.asyncio as redis

logger = logging.getLogger(__name__)

PILOT_ACTIVE_KEY = "kis:p2:active"
PILOT_ACTIVE_TTL_SECONDS = 180

#: Total elapsed budget for one best-effort flag operation, covering client
#: setup, the command, and cleanup. Enforced around the whole op because
#: redis-py >=7.4 lets URL query args override the socket kwargs below.
OP_BUDGET_SECONDS = 2.0


def _client() -> redis.Redis:
    from app.core.config import settings

    # Bound connect/read so a stalled Redis degrades open quickly instead of
    # blocking the runner loop or a collection run (fail-open handlers below).
    return redis.from_url(
        settings.get_redis_url(),
        socket_connect_timeout=1.0,
        socket_timeout=1.0,
        retry_on_timeout=False,
    )


async def mark_pilot_active() -> None:
    """Refresh the active flag; failures are logged, never raised."""
    try:
        async with asyncio.timeout(OP_BUDGET_SECONDS):
            client = _client()
            try:
                await client.set(PILOT_ACTIVE_KEY, "1", ex=PILOT_ACTIVE_TTL_SECONDS)
            finally:
                await client.aclose()
    except Exception as exc:  # noqa: BLE001 - flag is best-effort pacing only
        logger.warning("kis p2 active mark failed: %s", type(exc).__name__)


async def pilot_active() -> bool:
    """True while a live P2 runner is refreshing the flag."""
    try:
        async with asyncio.timeout(OP_BUDGET_SECONDS):
            client = _client()
            try:
                return bool(await client.exists(PILOT_ACTIVE_KEY))
            finally:
                await client.aclose()
    except Exception as exc:  # noqa: BLE001 - absence of the flag means no pacing
        logger.warning("kis p2 active check failed: %s", type(exc).__name__)
        return False
