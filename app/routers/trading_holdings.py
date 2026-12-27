"""Market-scoped holdings reads and machine-triggered refreshes."""

import asyncio
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, HTTPException, Response
from pydantic import BaseModel
from redis.exceptions import RedisError

from app.core.config import settings
from app.services.trading_holdings_cache import (
    WAIT_SECONDS,
    KeyState,
    RefreshReason,
    Snapshot,
    TradingHoldingsCache,
    get_trading_holdings_cache,
    read_uncached_holdings,
)
from app.services.trading_holdings_source import (
    ACCOUNTS_BY_MARKET,
    AccountMode,
    HoldingsConfigurationUnavailable,
    HoldingsKey,
    Market,
)

router = APIRouter()
CACHE_READ_SECONDS = 2


async def _read_cache_state(cache: TradingHoldingsCache, key: HoldingsKey) -> KeyState:
    try:
        async with asyncio.timeout(CACHE_READ_SECONDS):
            return await cache.get(key)
    except TimeoutError:
        raise RedisError("Holdings cache read timed out") from None


async def _get_account(
    cache: TradingHoldingsCache | None,
    account: AccountMode,
    market: Market,
    now: datetime,
) -> tuple[dict[str, Any], Snapshot | None, Snapshot | None]:
    snapshot = None
    refreshing = False
    stale = True
    error_class = None
    cached_snapshot = None
    try:
        key = HoldingsKey(account, market)
        async with asyncio.timeout(WAIT_SECONDS):
            if cache is not None:
                try:
                    state = await _read_cache_state(cache, key)
                    snapshot = state.snapshot
                    if snapshot is None:
                        _, snapshot = await cache.refresh(key, state)
                        stale = (await _read_cache_state(cache, key)).signal is not None
                    else:
                        stale = state.signal is not None or snapshot.stale(now)
                        if stale:
                            cache.refresh_in_background(key, state)
                            refreshing = True
                    cached_snapshot = snapshot
                except RedisError:
                    cache = None
            if cache is None and snapshot is None:
                snapshot = await read_uncached_holdings(key)
                stale = False
            if snapshot is not None and snapshot.inventory.price_unavailable:
                error_class = "price_unavailable"
    except HoldingsConfigurationUnavailable:
        error_class = "configuration_unavailable"
    except Exception:
        error_class = "read_failed"

    return (
        {
            "account": account,
            "status": "error" if error_class else "ok",
            "error_class": error_class,
            "positions": snapshot.inventory.positions if snapshot else [],
            "read_at": snapshot.read_at if snapshot else None,
            "verified_at": snapshot.verified_at if snapshot else None,
            "refreshing": refreshing,
            "stale": stale,
        },
        snapshot,
        cached_snapshot,
    )


@router.get("/trading/api/holdings")
async def get_holdings(response: Response, market: Market = "kr") -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    now = datetime.now(UTC)
    try:
        async with asyncio.timeout(CACHE_READ_SECONDS):
            cache = await get_trading_holdings_cache()
    except (RedisError, ValueError, TimeoutError):
        cache = None
    reads = [
        _get_account(cache, account, market, now)
        for account in ACCOUNTS_BY_MARKET[market]
        if account != "toss_live" or settings.toss_api_enabled
    ]
    if market == "crypto":
        # Preserve manual crypto visibility without adding a Redis
        # key or accepting it on the machine refresh route.
        reads.append(_get_account(None, "manual", market, now))
    results = await asyncio.gather(*reads)
    accounts = {account["account"]: account for account, _, _ in results}
    toss = accounts.get("toss_live")
    if toss:
        toss_symbols = {position["symbol"] for position in toss["positions"]}
        for account, snapshot, _ in results:
            if account["account"] == "manual" and snapshot:
                account["positions"] = [
                    position
                    for index, position in enumerate(account["positions"])
                    if index not in snapshot.inventory.manual_toss_indexes
                    or position["symbol"] not in toss_symbols
                ]

    ages = [
        max(0.0, (now - datetime.fromisoformat(snapshot.read_at)).total_seconds())
        for _, _, snapshot in results
        if snapshot is not None
    ]
    return {
        "market": market,
        "read_at": datetime.now(UTC).isoformat(),
        "cache_age_seconds": max(ages, default=None),
        "accounts": list(accounts.values()),
    }


class RefreshRequest(BaseModel):
    account_mode: AccountMode
    market: Market
    reason: RefreshReason
    event_ref: str | None = None


@router.post("/trading/api/holdings/refresh")
async def refresh_holdings(
    request: RefreshRequest, response: Response
) -> dict[str, Any]:
    if request.account_mode not in ACCOUNTS_BY_MARKET[request.market]:
        raise HTTPException(status_code=422, detail="Unsupported account/market pair")
    response.headers["Cache-Control"] = "no-store"
    if request.account_mode == "toss_live" and not settings.toss_api_enabled:
        return {"status": "error", "read_at": None}
    read_at = None
    try:
        key = HoldingsKey(request.account_mode, request.market)
        async with asyncio.timeout(WAIT_SECONDS):
            cache = await get_trading_holdings_cache()
            if request.reason != "periodic":
                await cache.mark_dirty(key)
            state = await cache.get(key)
            read_at = state.snapshot.read_at if state.snapshot else None
            # A concurrent reader may already have handled this signal.
            if request.reason != "periodic" and state.signal is None and state.snapshot:
                return {"status": "refreshed", "read_at": read_at}
            status, snapshot = await cache.refresh(
                key, state, periodic=request.reason == "periodic"
            )
            return {"status": status, "read_at": snapshot.read_at}
    except HoldingsConfigurationUnavailable:
        return {
            "status": "error",
            "read_at": read_at,
            "error_class": "configuration_unavailable",
        }
    except Exception:
        return {"status": "error", "read_at": read_at}
