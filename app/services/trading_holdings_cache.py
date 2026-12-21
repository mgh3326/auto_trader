"""Redis holdings snapshots and single-flight refresh for the HTTP API."""

import asyncio
import json
import logging
from collections import defaultdict
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import uuid4

from redis.asyncio import Redis
from redis.exceptions import WatchError
from sentry_sdk.integrations.logging import ignore_logger, ignore_logger_for_sentry_logs

from app.services.ohlcv_cache_common import create_redis_client
from app.services.trading_holdings_source import (
    HoldingsInventory,
    HoldingsKey,
    read_holdings_source,
)

logger = logging.getLogger(__name__)
metric_logger = logging.getLogger(f"{__name__}.metrics")
ignore_logger(metric_logger.name)
ignore_logger_for_sentry_logs(metric_logger.name)

FRESH_FOR = timedelta(minutes=10)
WAIT_SECONDS = 25
_LOCK_SECONDS = 30
RefreshReason = Literal["fill", "order_event", "periodic"]
RefreshStatus = Literal["unchanged", "replaced", "refreshed", "error"]


@dataclass(frozen=True)
class Snapshot:
    inventory: HoldingsInventory
    read_at: str
    verified_at: str

    def stale(self, now: datetime) -> bool:
        return now - datetime.fromisoformat(self.read_at) > FRESH_FOR


@dataclass(frozen=True)
class KeyState:
    snapshot: Snapshot | None
    signal: str | None


def _decode(raw: dict[str, str]) -> KeyState:
    entry = json.loads(raw["snapshot"]) if "snapshot" in raw else None
    snapshot = (
        Snapshot(
            inventory=HoldingsInventory(
                positions=entry["inventory"]["positions"],
                price_unavailable=entry["inventory"]["price_unavailable"],
                manual_toss_indexes=tuple(entry["inventory"]["manual_toss_indexes"]),
            ),
            read_at=entry["read_at"],
            verified_at=entry["verified_at"],
        )
        if entry is not None
        else None
    )
    return KeyState(snapshot, raw.get("dirty"))


def _changed_symbols(before: HoldingsInventory, after: HoldingsInventory) -> list[str]:
    def by_symbol(inventory: HoldingsInventory) -> dict[str, list[str]]:
        rows = defaultdict(list)
        for index, position in enumerate(inventory.positions):
            rows[position["symbol"]].append(
                json.dumps(
                    [
                        position["quantity"],
                        position.get("side"),
                        position["average_cost"],
                        position["currency"],
                        index in inventory.manual_toss_indexes,
                    ]
                )
            )
        return {symbol: sorted(values) for symbol, values in rows.items()}

    old, new = by_symbol(before), by_symbol(after)
    return sorted(
        symbol
        for symbol in old.keys() | new.keys()
        if old.get(symbol) != new.get(symbol)
    )


class TradingHoldingsCache:
    def __init__(self, redis: Redis) -> None:
        self.redis = redis
        self.background: dict[HoldingsKey, asyncio.Task[None]] = {}

    async def get(self, key: HoldingsKey) -> KeyState:
        return _decode(await self.redis.hgetall(key.redis_key))

    async def mark_dirty(self, key: HoldingsKey) -> None:
        # A generation allows publication to distinguish a signal present
        # before the broker read from a signal received while it was in flight.
        await self.redis.hset(key.redis_key, "dirty", uuid4().hex)

    def refresh_in_background(self, key: HoldingsKey, observed: KeyState) -> None:
        if key not in self.background:
            self.background[key] = asyncio.create_task(
                self._refresh_background(key, observed)
            )

    async def _refresh_background(self, key: HoldingsKey, observed: KeyState) -> None:
        try:
            async with asyncio.timeout(WAIT_SECONDS):
                await self.refresh(key, observed)
        except Exception:
            logger.info("Holdings background refresh failed: key=%s", key.redis_key)
        finally:
            self.background.pop(key, None)

    async def refresh(
        self, key: HoldingsKey, observed: KeyState, *, periodic: bool = False
    ) -> tuple[RefreshStatus, Snapshot]:
        redis_key = key.redis_key
        lock_key = f"{redis_key}:lock"
        token = uuid4().hex
        while True:
            if not await self.redis.set(lock_key, token, nx=True, ex=_LOCK_SECONDS):
                await asyncio.sleep(0.05)
                continue
            try:
                state = await self.get(key)
                previous = state.snapshot
                if (
                    previous is not None
                    and previous != observed.snapshot
                    and not state.signal
                ):
                    await self._release(lock_key, token)
                    if periodic:
                        same_inventory = (
                            observed.snapshot is not None
                            and not _changed_symbols(
                                observed.snapshot.inventory, previous.inventory
                            )
                        )
                        return ("unchanged" if same_inventory else "replaced"), previous
                    return "refreshed", previous

                inventory = await read_holdings_source(key)
                now = datetime.now(UTC).isoformat()
                changed = (
                    _changed_symbols(previous.inventory, inventory)
                    if periodic and previous is not None
                    else []
                )
                if periodic and previous is not None and not changed:
                    status, result = (
                        "unchanged",
                        replace(previous, verified_at=now, inventory=inventory),
                    )
                else:
                    status = "replaced" if periodic else "refreshed"
                    result = Snapshot(inventory, now, now)

                dirty = await self._publish(key, lock_key, token, state, result)
                if periodic and changed and not dirty and not state.signal:
                    metric_logger.info(
                        "holdings_unsignalled_change count=1 account_mode=%s market=%s symbols=%s",
                        key.account_mode,
                        key.market,
                        ",".join(changed),
                    )
                return status, result
            except asyncio.CancelledError:
                # Redis expires the lease. Cleanup I/O must not extend the
                # caller's timeout when cancellation interrupts a refresh.
                raise
            except Exception:
                await self._release(lock_key, token)
                raise

    async def _publish(
        self,
        key: HoldingsKey,
        lock_key: str,
        token: str,
        before: KeyState,
        result: Snapshot,
    ) -> bool:
        while True:
            try:
                async with self.redis.pipeline() as pipe:
                    await pipe.watch(key.redis_key, lock_key)
                    if await pipe.get(lock_key) != token:
                        raise TimeoutError("Holdings refresh lease expired")
                    dirty = await pipe.hget(key.redis_key, "dirty") != before.signal
                    pipe.multi()
                    pipe.hset(key.redis_key, "snapshot", json.dumps(asdict(result)))
                    if not dirty:
                        pipe.hdel(key.redis_key, "dirty")
                    pipe.delete(lock_key)
                    await pipe.execute()
                    return dirty
            except WatchError:
                continue

    async def _release(self, lock_key: str, token: str) -> None:
        try:
            async with self.redis.pipeline() as pipe:
                await pipe.watch(lock_key)
                if await pipe.get(lock_key) == token:
                    pipe.multi()
                    pipe.delete(lock_key)
                    await pipe.execute()
        except Exception:
            # The lease expires even if Redis stopped responding.
            logger.debug("Holdings refresh lease cleanup failed")


_shared_cache: TradingHoldingsCache | None = None
_init_lock = asyncio.Lock()


async def get_trading_holdings_cache() -> TradingHoldingsCache:
    global _shared_cache
    if _shared_cache is None:
        async with _init_lock:
            if _shared_cache is None:
                _shared_cache = TradingHoldingsCache(await create_redis_client())
    return _shared_cache


async def mark_holdings_dirty(key: HoldingsKey) -> None:
    await (await get_trading_holdings_cache()).mark_dirty(key)


_uncached_tasks: dict[HoldingsKey, asyncio.Task[Snapshot]] = {}


async def _read_uncached(key: HoldingsKey) -> Snapshot:
    async with asyncio.timeout(WAIT_SECONDS):
        inventory = await read_holdings_source(key)
    now = datetime.now(UTC).isoformat()
    return Snapshot(inventory, now, now)


async def read_uncached_holdings(key: HoldingsKey) -> Snapshot:
    """Bound and coalesce source reads in this process when there is no Redis key."""
    task = _uncached_tasks.get(key)
    if task is None:
        task = asyncio.create_task(_read_uncached(key))
        _uncached_tasks[key] = task

        def finished(done: asyncio.Task[Snapshot]) -> None:
            _uncached_tasks.pop(key, None)
            if not done.cancelled():
                done.exception()

        task.add_done_callback(finished)
    return await asyncio.shield(task)
