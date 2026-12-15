"""Follow stored candidate-scoring inputs and publish new snapshot IDs."""

import argparse
import asyncio
import logging
import signal
import socket
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID
from zoneinfo import ZoneInfo

from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

from app.services import order_draft_generator
from app.services.candidate_scoring.attempts import build_and_commit
from app.services.candidate_scoring.build import (
    pin_build_snapshot,
    publish_run,
    run_stream,
)
from app.services.candidate_scoring.changes import detect_changes
from app.services.candidate_scoring.policy import (
    DEFAULT_CONFIG,
    MARKETS,
    Market,
    Policy,
    load_policy,
)
from app.services.candidate_scoring.runs import read_run
from app.services.investment_stages.market_session import derive_market_session
from app.services.level_plans.scoring import SCORING_MARKET, SKIP_REASON
from app.services.market_events.session_calendar import regular_session_bounds
from scripts import build_level_plans

logger = logging.getLogger(__name__)
_POLL_SECONDS = 30
_KST = ZoneInfo("Asia/Seoul")
_LOCK = text("SELECT pg_try_advisory_lock(hashtextextended(:key, 0))")


def _in_session(market: Market, cutoff: datetime) -> bool:
    if market == "kr":
        from app.services.kr_quote_price import quote_session_at

        bounds = regular_session_bounds("kr", cutoff.astimezone(_KST).date())
        return bounds is not None and (
            bounds[0] <= cutoff < bounds[1]
            or quote_session_at(cutoff, "nxt") is not None
        )
    if market == "us":
        return derive_market_session("us", cutoff) is not None
    return True


async def _tick(
    db: AsyncSession,
    redis: Redis,
    market: Market,
    policy: Policy,
    cutoff: datetime,
    stop: asyncio.Event,
) -> None:
    if not _in_session(market, cutoff):
        return
    await pin_build_snapshot(db)
    base = await read_run(db, market, include_receipts=True)
    interval = timedelta(minutes=5 if market in ("kr", "us") else 15)
    if base is None or cutoff - datetime.fromisoformat(base["cutoff_at"]) < interval:
        return
    trigger = await detect_changes(db, market, base, cutoff)
    if trigger is None or stop.is_set():
        return
    run_id = await build_and_commit(db, market, cutoff, policy, trigger)
    await publish_run(redis, run_id, market, cutoff, "change")

    await _build_plans(db, market, run_id, cutoff)


async def _build_plans(
    db: AsyncSession, market: Market, run_id: UUID, cutoff: datetime
) -> None:
    markets = [
        plan
        for plan, scoring_market in SCORING_MARKET.items()
        if scoring_market == market
    ]
    if not markets:
        logger.info(
            "level plans skipped run_id=%s reason=%s", run_id, SKIP_REASON[market]
        )
        return

    def session_factory() -> AsyncSession:
        connection = db.bind
        if not isinstance(connection, AsyncConnection) or connection.invalidated:
            raise RuntimeError("candidate scoring follower lock connection unavailable")
        return AsyncSession(bind=connection)

    try:
        from app.core.config import settings

        args = build_level_plans.parse_args(
            [
                "--commit",
                "--from-scoring-run",
                str(run_id),
                "--markets",
                ",".join(markets),
            ]
        )
        code, report = await build_level_plans.run(
            args,
            session_factory=session_factory,
            now=cutoff,
            top_n=settings.LEVEL_PLANS_TOP_N,
            require_scoring_run=True,
        )
        if code:
            logger.warning(
                "level plans failed run_id=%s markets=%s not_stored=%s",
                run_id,
                sorted(report.get("failures", {})),
                report.get("not_stored_batches", {}),
            )
    except Exception as exc:  # noqa: BLE001 - scoring is already committed
        logger.warning(
            "level plans failed run_id=%s error=%s", run_id, type(exc).__name__
        )
        return
    # hk 9129: only markets whose plan batch was committed from this run go on,
    # pinned to that batch and run; a failed market makes no drafts.
    stored = report.get("stored_batches") or {}
    runs = (report.get("from_scoring_run") or {}).get("runs") or {}
    pinned = {
        market: batch_id
        for market, batch_id in stored.items()
        if market in markets
        and runs.get(market)
        and str(UUID(str(runs[market]))) == str(run_id)
    }
    if pinned:
        await _generate_drafts(
            session_factory,
            list(pinned),
            run_id,
            batches=pinned,
            runs={market: str(run_id) for market in pinned},
        )


async def _generate_drafts(
    session_factory: Callable[[], AsyncSession],
    markets: list[str],
    run_id: UUID,
    *,
    batches: dict[str, int] | None = None,
    runs: dict[str, str] | None = None,
) -> None:
    """Fill the order draft box from the plans just built (hk 8546), gated."""
    try:
        from app.core.config import settings

        if settings.ORDER_DRAFTS_ENABLED is not True:
            return
        report = await order_draft_generator.generate(
            session_factory,
            [m for m in markets if m in order_draft_generator.GENERATOR_MARKETS],
            commit=True,
            batches=batches,
            runs=runs,
        )
        for market, result in report["markets"].items():
            logger.info(
                "order drafts run_id=%s market=%s saved=%d withdrawn=%d "
                "kept_holdings_unread=%d kept_unproven_batch=%d refused=%s",
                run_id,
                market,
                len(result.get("saves", ())),
                len(result.get("withdrawals", ())),
                result.get("kept_holdings_unread", 0),
                result.get("kept_unproven_batch", 0),
                [(r["symbol"], r["error"]) for r in result.get("refused", ())],
            )
        if report["failures"]:
            logger.warning(
                "order drafts failed run_id=%s markets=%s",
                run_id,
                report["failures"],
            )
    except Exception as exc:  # noqa: BLE001 - drafts never stop the follower
        logger.warning(
            "order drafts failed run_id=%s error=%s", run_id, type(exc).__name__
        )


def _host_id() -> str:
    # The container mounts the host's machine ID, so it contends with a
    # native process on that host even when Docker changes the hostname.
    path = Path("/etc/machine-id")
    return path.read_text().strip() if path.exists() else socket.gethostname()


async def _health(markets: Sequence[Market]) -> None:
    while True:
        logger.info("candidate scoring follower healthy markets=%s", ",".join(markets))
        await asyncio.sleep(60)


async def follow(
    engine: AsyncEngine,
    redis: Redis,
    markets: Sequence[Market],
    policy: Policy,
    stop: asyncio.Event,
    host_id: str,
    *,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> int:
    # Use the lock's backend for every read and write. If it disconnects,
    # exit rather than allowing an unlocked connection to continue.
    async with engine.connect() as connection:
        if not await connection.scalar(
            _LOCK, {"key": f"candidate-scoring-follower:{host_id}"}
        ):
            logger.warning("candidate scoring follower lock already held")
            return 75
        await connection.commit()
        heartbeat = asyncio.create_task(_health(markets))
        try:
            while not stop.is_set():
                for market in markets:
                    if stop.is_set():
                        break
                    async with AsyncSession(bind=connection) as db:
                        await _tick(db, redis, market, policy, clock(), stop)
                    if connection.invalidated:
                        raise RuntimeError(
                            "candidate scoring follower lost its lock connection"
                        )
                try:
                    await asyncio.wait_for(stop.wait(), timeout=_POLL_SECONDS)
                except TimeoutError:
                    pass
        finally:
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)
        # The dedicated NullPool connection closes and releases the session lock.
    return 0


async def _run(markets: Sequence[Market], config: Path) -> int:
    from app.core.config import settings

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    policy = load_policy(config)
    engine = create_async_engine(settings.DATABASE_URL, poolclass=NullPool)
    try:
        async with run_stream(settings.get_redis_url()) as redis:
            return await follow(engine, redis, markets, policy, stop, _host_id())
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("markets", nargs="+", choices=MARKETS)
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    raise SystemExit(asyncio.run(_run(tuple(dict.fromkeys(args.markets)), args.config)))


if __name__ == "__main__":
    main()
