"""Serialize captures and publish the resulting run."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import date

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.benchmarks.store import BenchmarkRun, Provider, publish
from app.services.kr_signals.store import SignalMarket

_PROVIDER_LOCK = {
    "quantus_signals": 1,
    "quantus_screener": 2,
    "tradingview_screener": 3,
    "toss_screener": 4,
}
_ACTIVE: dict[
    Provider, tuple[SignalMarket, str, date, asyncio.Future[BenchmarkRun]]
] = {}


class CaptureBusy(Exception):
    """The provider is handling another capture."""


async def capture(
    db: AsyncSession,
    provider: Provider,
    preset: str,
    day: date,
    fetch: Callable[[], Awaitable[BenchmarkRun]],
    *,
    market: SignalMarket = "kr",
) -> BenchmarkRun:
    """Share identical in-process requests and reject contention across workers."""
    active = _ACTIVE.get(provider)
    if active is not None:
        active_market, active_preset, active_day, result = active
        if (market, preset, day) != (active_market, active_preset, active_day):
            raise CaptureBusy
        return await asyncio.shield(result)

    result = asyncio.get_running_loop().create_future()
    _ACTIVE[provider] = (market, preset, day, result)
    try:
        async with db.begin():
            lock = await db.execute(
                text("SELECT pg_try_advisory_xact_lock(8731, :provider_lock)"),
                {"provider_lock": _PROVIDER_LOCK[provider]},
            )
            if not lock.scalar_one():
                raise CaptureBusy
            run = await fetch()
            await publish(db, run)
        result.set_result(run)
        return run
    except asyncio.CancelledError:
        result.cancel()
        raise
    except Exception as exc:
        result.set_exception(exc)
        result.exception()
        raise
    finally:
        del _ACTIVE[provider]
