"""Serialize captures and publish the resulting run."""

from collections.abc import Awaitable, Callable
from datetime import date, datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.benchmarks.store import BenchmarkRun, Provider, latest, publish

_PROVIDER_LOCK = {
    "quantus_signals": 1,
    "quantus_screener": 2,
    "tradingview_screener": 3,
}


async def capture(
    db: AsyncSession,
    provider: Provider,
    preset: str,
    day: date,
    fetch: Callable[[], Awaitable[BenchmarkRun]],
) -> BenchmarkRun:
    """Reuse a matching publication made while this request waited for the provider."""
    async with db.begin():
        started: datetime = (
            await db.execute(text("SELECT clock_timestamp()"))
        ).scalar_one()
        await db.execute(
            text("SELECT pg_advisory_xact_lock(8731, :provider_lock)"),
            {"provider_lock": _PROVIDER_LOCK[provider]},
        )
        previous = await latest(db, provider, preset, day)
        if previous is not None and previous.fetched_at >= started:
            return previous
        run = await fetch()
        await publish(db, run)
    return run
