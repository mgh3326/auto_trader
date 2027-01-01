"""Follow stored candidate-scoring inputs and publish new snapshot IDs."""

import argparse
import asyncio
import logging
import signal
import socket
import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID
from zoneinfo import ZoneInfo

from asyncpg import exceptions as asyncpg_errors
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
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
_BACKOFF_SECONDS = (30, 60, 120, 300)
_GIVE_UP_SECONDS = 60 * 60
# SQLSTATE class 08 (connection exception) and the three server shutdown codes.
_LOST_SQLSTATES = ("08", "57P01", "57P02", "57P03")


class LockConnectionLost(RuntimeError):
    """The connection that holds the follower lock is gone."""


class FollowerGaveUp(RuntimeError):
    """No whole pass for too long after a loss, so the run must fail."""


def is_connection_lost(exc: BaseException, *, connecting: bool) -> bool:
    """The one rule for which failures get a new connection (hk 12513)."""
    if connecting and isinstance(exc, OSError):  # TimeoutError is an OSError
        return True
    pending: list[BaseException | None] = [exc]
    seen: set[int] = set()
    while pending:
        error = pending.pop()
        if error is None or id(error) in seen:
            continue
        seen.add(id(error))
        if isinstance(
            error, LockConnectionLost | asyncpg_errors.ConnectionDoesNotExistError
        ):
            return True
        if isinstance(error, DBAPIError) and error.connection_invalidated:
            return True
        if isinstance(
            error, asyncpg_errors.InterfaceError
        ) and "connection is closed" in str(error):
            return True
        if str(getattr(error, "sqlstate", None)).startswith(_LOST_SQLSTATES):
            return True
        # Causes only: an error raised while handling a loss is its own error.
        pending += [error.__cause__, getattr(error, "orig", None)]
    return False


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
            raise LockConnectionLost(
                "candidate scoring follower lock connection unavailable"
            )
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


async def _wait_for_stop(stop: asyncio.Event, seconds: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), timeout=seconds)
    except TimeoutError:
        pass


async def follow(
    engine: AsyncEngine,
    redis: Redis,
    markets: Sequence[Market],
    policy: Policy,
    stop: asyncio.Event,
    host_id: str,
    *,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    on_locked: Callable[[], None] = lambda: None,
    on_pass: Callable[[], None] = lambda: None,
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
        # SQLAlchemy reconnects an invalidated connection by itself, on a backend
        # without the lock, so keep hold of the backend that took it.
        backend = (await connection.get_raw_connection()).driver_connection
        on_locked()
        heartbeat = asyncio.create_task(_health(markets))
        try:
            while not stop.is_set():
                for market in markets:
                    if stop.is_set():
                        break
                    try:
                        async with AsyncSession(bind=connection) as db:
                            await _tick(db, redis, market, policy, clock(), stop)
                    except Exception as exc:
                        # A build that swallows the disconnect fails later with
                        # an error that no longer names it (PendingRollbackError).
                        if backend.is_closed() and not is_connection_lost(
                            exc, connecting=False
                        ):
                            raise LockConnectionLost(
                                "candidate scoring follower lost its lock connection"
                            ) from exc
                        raise
                    if connection.invalidated or backend.is_closed():
                        raise LockConnectionLost(
                            "candidate scoring follower lost its lock connection"
                        )
                else:
                    on_pass()
                await _wait_for_stop(stop, _POLL_SECONDS)
        finally:
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)
        # The dedicated NullPool connection closes and releases the session lock.
    return 0


async def follow_reconnecting(
    engine: AsyncEngine,
    redis: Redis,
    markets: Sequence[Market],
    policy: Policy,
    stop: asyncio.Event,
    host_id: str,
    *,
    monotonic: Callable[[], float] = time.monotonic,
    wait: Callable[[asyncio.Event, float], Awaitable[None]] = _wait_for_stop,
) -> int:
    """Call follow() again, on a newly locked connection, after a lost one."""
    passed_at = monotonic()  # the last whole pass, or the start of the process
    lost_at: float | None = None  # set from a loss until the lock is held again
    attempt = 0
    locked = False

    def on_locked() -> None:
        nonlocal locked, lost_at
        locked = True
        if lost_at is not None:
            logger.info(
                "candidate scoring follower reconnected away_seconds=%.0f",
                monotonic() - lost_at,
            )
            lost_at = None

    def on_pass() -> None:
        nonlocal passed_at, attempt
        passed_at = monotonic()
        attempt = 0

    # A loss during build_and_commit needs no step of its own: ticks carry no
    # state, and the next one reads the newest stored run as its base.
    while True:
        locked = False
        try:
            code = await follow(
                engine,
                redis,
                markets,
                policy,
                stop,
                host_id,
                on_locked=on_locked,
                on_pass=on_pass,
            )
        except Exception as exc:
            if not is_connection_lost(exc, connecting=not locked):
                raise
            reason = type(exc).__name__
        else:
            # 75 at the first attempt is another follower. After a loss it can
            # be the server still holding our old backend.
            if code != 75 or lost_at is None:
                return code
            reason = "LockNotWon"
        if lost_at is None:
            lost_at = monotonic()
        stalled = monotonic() - passed_at
        if stalled >= _GIVE_UP_SECONDS:
            logger.error(
                "candidate scoring follower gave up no_pass_seconds=%.0f error=%s",
                stalled,
                reason,
            )
            # Raised outside the handler: the traceback carries no SQL.
            raise FollowerGaveUp(f"no whole pass after a lost connection: {reason}")
        attempt += 1
        seconds = _BACKOFF_SECONDS[min(attempt, len(_BACKOFF_SECONDS)) - 1]
        logger.warning(
            "candidate scoring follower disconnected error=%s attempt=%d "
            "wait_seconds=%d",
            reason,
            attempt,
            seconds,
        )
        await wait(stop, seconds)
        if stop.is_set():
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
            return await follow_reconnecting(
                engine, redis, markets, policy, stop, _host_id()
            )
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
