"""Daily candle sync orchestrator.

Composes:
- kis_daily_fetcher (KR + US primary)
- upbit daily fetcher (crypto primary)
- yahoo_us_fallback (US fallback only)
- DailyCandlesRepository (DB boundary)

Pure orchestration. The actual external-API calls live in the
fetcher modules; the SQL lives in the repository.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import uuid4

import pandas as pd
from sqlalchemy.exc import DBAPIError, InterfaceError, OperationalError
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from app.core.async_rate_limiter import AsyncSlidingWindowRateLimiter
from app.core.symbol import to_db_symbol, to_upbit_symbol
from app.core.timezone import today_kst
from app.services.daily_candles.constants import KR_OFFICIAL_RECONCILE_DAYS
from app.services.daily_candles.converters import frame_to_rows
from app.services.daily_candles.crypto_identity import upbit_daily_candle_partition
from app.services.daily_candles.kr_daily_bars import drop_same_day_kr_rows
from app.services.daily_candles.repository import (
    DailyCandleRow,
    DailyCandlesRepository,
    MarketKey,
)
from app.services.daily_candles.yahoo_us_fallback import YahooFallbackRow

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class SyncTarget:
    market: MarketKey
    symbol: str
    partition: str  # exchange / venue / market


def _is_job_wide_database_failure(exc: BaseException) -> bool:
    """True for database infrastructure errors that must abort the whole job.

    Covers a dropped connection, a pool checkout timeout (pool exhausted) and a
    DBAPI error whose connection was invalidated. A statement-level DBAPI error
    on one symbol stays symbol-local.
    """
    if isinstance(exc, InterfaceError | OperationalError | PoolTimeoutError):
        return True
    return isinstance(exc, DBAPIError) and exc.connection_invalidated


@dataclass(frozen=True, slots=True)
class SyncOneResult:
    target: SyncTarget
    rows_upserted: int
    fallback_used: bool
    skipped_reason: str | None = None
    in_progress_dropped: int = 0


KISKrFetcher = Callable[..., Awaitable["pd.DataFrame"]]
KISUsFetcher = Callable[..., Awaitable["pd.DataFrame"]]
YahooUsFetcher = Callable[..., Awaitable[list[YahooFallbackRow]]]
UpbitCryptoFetcher = Callable[..., Awaitable["pd.DataFrame"]]
TossDailyFetcher = Callable[..., Awaitable["pd.DataFrame"]]
UsLaneFetcher = Callable[[SyncTarget, int], Awaitable[pd.DataFrame]]


@dataclass(slots=True)
class UsDailyLane:
    """One source's US daily fetch budget and concurrency boundary."""

    name: str
    source: str
    fetcher: UsLaneFetcher
    max_concurrency: int
    rate_per_second: int
    limiter: Any | None = None
    _semaphore: asyncio.Semaphore = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if self.max_concurrency < 1:
            raise ValueError("max_concurrency must be positive")
        self._semaphore = asyncio.Semaphore(self.max_concurrency)
        if self.limiter is None:
            self.limiter = AsyncSlidingWindowRateLimiter(
                rate=self.rate_per_second, period=1.0, name=f"daily-us-{self.name}"
            )

    async def fetch(
        self, target: SyncTarget, horizon_bars: int
    ) -> tuple[pd.DataFrame, datetime]:
        async with self._semaphore:
            await self.limiter.acquire()
            started = datetime.now(UTC)
            frame = await self.fetcher(target, horizon_bars)
            return frame, started


class NoDataError(RuntimeError):
    """All US daily sources completed without rows for a symbol."""


# (symbol, exchange-or-None) pairs of currently held US symbols; see the
# holdings-union docstring on ``sync_market_universe``.
UsHoldingsLoader = Callable[[], Awaitable[list[tuple[str, str | None]]]]


class DailyCandleSyncService:
    def __init__(
        self,
        *,
        repository: DailyCandlesRepository,
        kis_kr_fetcher: KISKrFetcher,
        kis_us_fetcher: KISUsFetcher,
        yahoo_us_fetcher: YahooUsFetcher,
        upbit_crypto_fetcher: UpbitCryptoFetcher,
        toss_kr_fetcher: TossDailyFetcher | None = None,
        toss_us_fetcher: TossDailyFetcher | None = None,
        us_holdings_loader: UsHoldingsLoader | None = None,
        upbit_holdings_loader: Callable[[], Awaitable[set[str]]] | None = None,
        close_callbacks: list[Callable[[], object]] | None = None,
        kst_today: Callable[[], date] | None = None,
        us_daily_lanes: list[UsDailyLane] | None = None,
        indicator_builder: Callable[[str, list[str] | None, int], Awaitable[int]]
        | None = None,
    ) -> None:
        self._repository = repository
        self._kis_kr = kis_kr_fetcher
        self._kis_us = kis_us_fetcher
        self._yahoo_us = yahoo_us_fetcher
        self._upbit = upbit_crypto_fetcher
        self._toss_kr = toss_kr_fetcher
        self._toss_us = toss_us_fetcher
        self._us_holdings_loader = us_holdings_loader
        self._upbit_holdings_loader = upbit_holdings_loader
        self._close_callbacks = close_callbacks or []
        self._kst_today = kst_today
        self._us_daily_lanes = us_daily_lanes
        self._indicator_builder = indicator_builder
        self._yahoo_semaphore = asyncio.Semaphore(5)

    def _run_date(self) -> date:
        return self._kst_today() if self._kst_today is not None else today_kst()

    async def close(self) -> None:
        """Release resources owned by the default service factory."""
        for callback in self._close_callbacks:
            result = callback()
            if inspect.isawaitable(result):
                await result

    async def sync_one(self, *, target: SyncTarget, horizon_bars: int) -> SyncOneResult:
        if target.market == MarketKey.KR:
            return await self._sync_kr(target, horizon_bars)
        if target.market == MarketKey.US:
            return await self._sync_us(target, horizon_bars)
        return await self._sync_crypto(target, horizon_bars)

    async def _sync_kr(self, target: SyncTarget, horizon_bars: int) -> SyncOneResult:
        fallback_used = False
        rows: list[DailyCandleRow] = []
        kis_errored = False
        # Taken before each request: only a value requested after a bar settled
        # may confirm the stored one (see the repository).
        started = datetime.now(UTC)
        try:
            frame = await self._kis_kr(code=target.symbol, n=horizon_bars)
            rows = frame_to_rows(
                frame,
                symbol=target.symbol,
                partition=target.partition,
                source="kis",
                fetch_started_at=started,
            )
        except Exception as exc:
            # ROB-706: a KIS exception/timeout is as much a fallback trigger as
            # empty rows (the 2026-07-04 maintenance RAISED, it did not return []).
            # Fall back only when a Toss fetcher is wired; otherwise preserve
            # today's behavior and re-raise.
            if self._toss_kr is None:
                raise
            kis_errored = True
            logger.warning(
                "KIS raised for KR symbol=%s; attempting Toss fallback: %s",
                target.symbol,
                exc,
            )
        if not rows and self._toss_kr is not None:
            if not kis_errored:
                logger.warning(
                    "KIS returned no rows for KR symbol; attempting Toss fallback symbol=%s",
                    target.symbol,
                )
            started = datetime.now(UTC)
            toss_frame = await self._toss_kr(symbol=target.symbol, n=horizon_bars)
            rows = frame_to_rows(
                toss_frame,
                symbol=target.symbol,
                partition=target.partition,
                source="toss",
                fetch_started_at=started,
            )
            fallback_used = True
        rows, in_progress_dropped = drop_same_day_kr_rows(
            rows, run_date=self._run_date()
        )
        try:
            upserted = await self._repository.upsert_rows(
                market=target.market, rows=rows
            )
        except Exception:
            await self._repository.session.rollback()
            raise
        await self._commit_or_rollback()
        return SyncOneResult(
            target=target,
            rows_upserted=upserted,
            fallback_used=fallback_used,
            in_progress_dropped=in_progress_dropped,
        )

    async def _sync_us(self, target: SyncTarget, horizon_bars: int) -> SyncOneResult:
        lanes = self._us_lanes()
        lane_index = self._assigned_lane_index(target.symbol, len(lanes))
        _target, rows, fallback_used, error = await self._fetch_us_target(
            target, lane_index, lanes, horizon_bars, stats=None, assigned=None
        )
        if error is not None:
            if isinstance(error, NoDataError):
                return SyncOneResult(
                    target=target,
                    rows_upserted=0,
                    fallback_used=fallback_used,
                    skipped_reason="no_data",
                )
            raise error
        upserted = await self._repository.upsert_rows(market=target.market, rows=rows)
        await self._commit_or_rollback()
        return SyncOneResult(
            target=target,
            rows_upserted=upserted,
            fallback_used=fallback_used,
        )

    async def _sync_crypto(
        self, target: SyncTarget, horizon_bars: int
    ) -> SyncOneResult:
        canonical_partition = upbit_daily_candle_partition(target.symbol)
        if target.partition != canonical_partition:
            raise ValueError(
                "Crypto daily-candle target partition must match its canonical "
                f"Upbit symbol identity: symbol={target.symbol!r}, "
                f"partition={target.partition!r}, expected={canonical_partition!r}"
            )
        started = datetime.now(UTC)
        # The Upbit day cache holds closed buckets only, so a cached bar was
        # received after it settled.
        frame = await self._upbit(market=target.symbol, days=horizon_bars)
        rows = frame_to_rows(
            frame,
            symbol=target.symbol,
            partition=target.partition,
            source="upbit",
            fetch_started_at=started,
        )
        upserted = await self._repository.upsert_rows(market=target.market, rows=rows)
        await self._commit_or_rollback()
        return SyncOneResult(target=target, rows_upserted=upserted, fallback_used=False)

    async def sync_market_universe(
        self, *, market: str, horizon_bars: int
    ) -> dict[str, Any]:
        """Run sync_one for every active (symbol, partition) pair in the market.

        Target universe rules (resolution helpers wire to existing services):
        - kr: union of active rows from kr_symbol_universe + KIS KR holdings + manual KR holdings.
        - us: union of active rows from us_symbol_universe + KIS US holdings + manual US holdings.
        - crypto: union of active upbit_symbol_universe rows and held Upbit KRW markets.
        """
        targets = await self._resolve_universe(market=market)
        if market == "us":
            result = await self._sync_us_universe(
                targets=targets, horizon_bars=horizon_bars
            )
            if self._indicator_builder is not None:
                result["daily_indicators_inserted"] = await self._indicator_builder(
                    market, [target.symbol for target in targets], horizon_bars
                )
            return result
        rows_total = 0
        fallback_count = 0
        skipped = 0
        in_progress_dropped = 0
        failed_symbols: list[dict[str, str]] = []
        for target in targets:
            try:
                result = await self.sync_one(target=target, horizon_bars=horizon_bars)
            except Exception as exc:
                if _is_job_wide_database_failure(exc):
                    # A disconnected or exhausted database is job-wide
                    # infrastructure failure, not a symbol-local candle failure.
                    # Let the entrypoint report its existing status=failed result.
                    await self._repository.session.rollback()
                    raise
                # A symbol-local failure (for example a newly listed symbol with
                # no history at the fallback provider) must not abort the whole
                # market. A failed statement can leave the shared session unusable
                # for the next symbol. Seeds are committed before this loop, so
                # this rollback cannot undo the newly created instruments.
                await self._repository.session.rollback()
                error_class = type(exc).__name__
                logger.warning(
                    "Daily-candle sync failed market=%s symbol=%s error_class=%s",
                    market,
                    target.symbol,
                    error_class,
                )
                failed_symbols.append(
                    {"symbol": target.symbol, "error_class": error_class}
                )
                continue
            rows_total += result.rows_upserted
            in_progress_dropped += result.in_progress_dropped
            if result.fallback_used:
                fallback_count += 1
            if result.skipped_reason:
                skipped += 1
        official: dict[str, int] | None = None
        indicators: dict[str, int] = {}
        if market == "kr":
            logger.info(
                "KR daily sync: dropped %d in-progress bar(s) dated on or after the run's KST date",
                in_progress_dropped,
            )
            official = await self._reconcile_kr_with_official()
            if self._indicator_builder is not None:
                # Official reconciliation can also correct inactive symbols.
                indicators["daily_indicators_inserted"] = await self._indicator_builder(
                    market, None, horizon_bars
                )
        failed_count = len(failed_symbols)
        status = (
            "failed"
            if targets and failed_count == len(targets)
            else "partial"
            if failed_count
            else "ok"
        )
        return {
            "status": status,
            "market": market,
            "targets_total": len(targets),
            "rows_upserted": rows_total,
            "fallback_count": fallback_count,
            "skipped": skipped,
            "failed_symbols": failed_symbols,
            "failed_count": failed_count,
            **({"official_reconcile": official} if official is not None else {}),
            **indicators,
        }

    async def _reconcile_kr_with_official(self) -> dict[str, int]:
        """Re-apply official closes over what this run just wrote (hk 8568)."""
        run_date = self._run_date()
        try:
            result = await self._repository.reconcile_kr_with_official(
                start=run_date - timedelta(days=KR_OFFICIAL_RECONCILE_DAYS),
                end=run_date - timedelta(days=1),
            )
        except Exception:
            await self._repository.session.rollback()
            raise
        if result.corrected:
            await self._commit_or_rollback()
        logger.info(
            "KR daily sync: official reconcile corrected=%d left_unverified=%d",
            result.corrected,
            result.left_unverified,
        )
        return {
            "corrected": result.corrected,
            "left_unverified": result.left_unverified,
        }

    def _us_lanes(self) -> list[UsDailyLane]:
        if self._us_daily_lanes is not None:
            return self._us_daily_lanes
        lanes: list[UsDailyLane] = [
            UsDailyLane(
                name="kis",
                source="kis",
                fetcher=lambda target, n: self._kis_us(
                    symbol=target.symbol, exchange_code=target.partition, n=n
                ),
                max_concurrency=10,
                rate_per_second=10,
            )
        ]
        if self._toss_us is not None:
            lanes.append(
                UsDailyLane(
                    name="toss",
                    source="toss_fallback",
                    fetcher=lambda target, n: self._toss_us(symbol=target.symbol, n=n),
                    max_concurrency=15,
                    rate_per_second=5,
                )
            )
        self._us_daily_lanes = lanes
        return lanes

    async def _sync_us_universe(
        self, *, targets: list[SyncTarget], horizon_bars: int
    ) -> dict[str, Any]:
        started = time.monotonic()
        lanes = self._us_lanes()
        if not lanes:
            raise RuntimeError("US daily sync requires at least one source lane")
        stats = {
            lane.name: {"attempted": 0, "rows": 0, "empty": 0, "errors": 0}
            for lane in lanes
        }
        assigned = {lane.name: 0 for lane in lanes}
        rows_total = 0
        fallback_count = 0
        failures: dict[str, Exception] = {}
        # Release the universe SELECT transaction before the potentially long
        # fetch phase, then fetch and persist bounded chunks for durable progress.
        await self._repository.session.rollback()
        for offset in range(0, len(targets), 100):
            target_chunk = targets[offset : offset + 100]
            chunk = await asyncio.gather(
                *(
                    self._fetch_us_target(
                        target,
                        self._assigned_lane_index(target.symbol, len(lanes)),
                        lanes,
                        horizon_bars,
                        stats,
                        assigned,
                    )
                    for target in target_chunk
                )
            )
            for target, rows, _fallback, error in chunk:
                if error is not None and not rows:
                    failures[target.symbol] = error
                    logger.warning(
                        "Daily-candle sync failed market=us symbol=%s error_class=%s",
                        target.symbol,
                        type(error).__name__,
                    )
            for _target, rows, fallback_used, _error in chunk:
                if rows and fallback_used:
                    fallback_count += 1
            row_groups = {
                target.symbol: rows for target, rows, _fallback, _error in chunk if rows
            }
            if not row_groups:
                continue
            rows_total += await self._write_us_chunk(row_groups, failures)

        failed_symbols = [
            {"symbol": symbol, "error_class": type(error).__name__}
            for symbol, error in sorted(failures.items())
        ]
        failed_count = len(failed_symbols)
        status = (
            "failed"
            if targets and failed_count == len(targets)
            else "partial"
            if failed_count
            else "ok"
        )
        elapsed = max(time.monotonic() - started, 0.001)
        return {
            "status": status,
            "market": "us",
            "targets_total": len(targets),
            "rows_upserted": rows_total,
            "fallback_count": fallback_count,
            "skipped": 0,
            "failed_symbols": failed_symbols,
            "failed_count": failed_count,
            "lane_counts": stats,
            "lane_fallbacks": assigned,
            "throughput_symbols_per_second": round(len(targets) / elapsed, 2),
        }

    @staticmethod
    def _assigned_lane_index(symbol: str, lane_count: int) -> int:
        digest = hashlib.sha256(symbol.encode("utf-8")).digest()
        return int.from_bytes(digest[:8], "big") % lane_count

    async def _fetch_us_target(
        self,
        target: SyncTarget,
        first_lane_index: int,
        lanes: list[UsDailyLane],
        horizon_bars: int,
        stats: dict[str, dict[str, int]] | None,
        assigned: dict[str, int] | None,
    ) -> tuple[SyncTarget, list[DailyCandleRow], bool, Exception | None]:
        last_error: Exception | None = None
        for offset in range(len(lanes)):
            lane = lanes[(first_lane_index + offset) % len(lanes)]
            if stats is not None:
                stats[lane.name]["attempted"] += 1
            if offset and assigned is not None:
                assigned[lane.name] += 1
            try:
                frame, started = await lane.fetch(target, horizon_bars)
                rows = frame_to_rows(
                    frame,
                    symbol=target.symbol,
                    partition=target.partition,
                    source=lane.source,
                    fetch_started_at=started,
                )
            except Exception as exc:
                if _is_job_wide_database_failure(exc):
                    raise
                if stats is not None:
                    stats[lane.name]["errors"] += 1
                last_error = exc
                logger.warning(
                    "US daily lane failed lane=%s symbol=%s error_class=%s",
                    lane.name,
                    target.symbol,
                    type(exc).__name__,
                )
                continue
            if rows:
                if stats is not None:
                    stats[lane.name]["rows"] += len(rows)
                return target, rows, offset > 0, None
            if stats is not None:
                stats[lane.name]["empty"] += 1

        try:
            async with self._yahoo_semaphore:
                started = datetime.now(UTC)
                yahoo_rows = await self._yahoo_us(symbol=target.symbol, n=horizon_bars)
        except Exception as exc:
            return target, [], True, exc
        if yahoo_rows:
            rows = [
                DailyCandleRow(
                    time_utc=row.time_utc,
                    symbol=row.symbol,
                    partition=target.partition,
                    open=row.open,
                    high=row.high,
                    low=row.low,
                    close=row.close,
                    adj_close=row.adj_close,
                    volume=row.volume,
                    value=row.value,
                    source="yahoo_fallback",
                    fetch_started_at=started,
                )
                for row in yahoo_rows
            ]
            return target, rows, True, None
        return target, [], True, last_error or NoDataError("no US daily rows")

    async def _write_us_chunk(
        self,
        row_groups: dict[str, list[DailyCandleRow]],
        failures: dict[str, Exception],
    ) -> int:
        all_rows = [row for rows in row_groups.values() for row in rows]
        try:
            written = await self._repository.upsert_rows(
                market=MarketKey.US, rows=all_rows
            )
            await self._commit_or_rollback()
            return written
        except Exception as exc:
            await self._repository.session.rollback()
            if _is_job_wide_database_failure(exc):
                raise
            logger.warning(
                "US daily candle batch write failed; isolating symbols error_class=%s",
                type(exc).__name__,
            )
        written = 0
        for symbol, rows in row_groups.items():
            try:
                symbol_written = await self._repository.upsert_rows(
                    market=MarketKey.US, rows=rows
                )
                await self._commit_or_rollback()
                written += symbol_written
            except Exception as exc:
                await self._repository.session.rollback()
                if _is_job_wide_database_failure(exc):
                    raise
                failures[symbol] = exc
        return written

    async def _resolve_universe(self, *, market: str) -> list[SyncTarget]:
        """Return list of (market, symbol, partition) targets to sync.

        Wires to the existing universe services. Implementation reads
        the per-market universe tables directly via the repository's
        session (we get it from the repository which already holds an
        AsyncSession).
        """
        from sqlalchemy import text

        session = self._repository.session

        if market == "kr":
            sql = text(
                "SELECT symbol FROM public.kr_symbol_universe"
                " WHERE is_active = TRUE ORDER BY symbol"
            )
            result = await session.execute(sql)
            return [
                SyncTarget(market=MarketKey.KR, symbol=row.symbol, partition="KRX")
                for row in result
            ]
        if market == "us":
            sql = text(
                "SELECT symbol, exchange FROM public.us_symbol_universe"
                " WHERE is_active = TRUE ORDER BY symbol"
            )
            result = await session.execute(sql)
            exchanges = {str(row.symbol): str(row.exchange) for row in result}
            if self._us_holdings_loader is not None:
                for raw_symbol, raw_exchange in await self._us_holdings_loader():
                    symbol = to_db_symbol(str(raw_symbol or "").strip().upper())
                    if not symbol or symbol in exchanges:
                        continue
                    exchange = str(raw_exchange or "").strip().upper()
                    if exchange not in {"NASD", "NYSE", "AMEX"}:
                        # A held symbol missing from the active set may still be
                        # registered (inactive) in the universe; read its
                        # recorded exchange directly — the active-only resolver
                        # could never succeed here by construction.
                        try:
                            lookup = await session.execute(
                                text(
                                    "SELECT exchange FROM public.us_symbol_universe"
                                    " WHERE symbol = :symbol"
                                ),
                                {"symbol": symbol},
                            )
                        except Exception:
                            await session.rollback()
                            logger.warning(
                                "US daily sync: held symbol %s exchange lookup "
                                "failed; skipping",
                                symbol,
                            )
                            continue
                        row = lookup.first()
                        if row is None:
                            logger.warning(
                                "US daily sync: held symbol %s has no resolvable "
                                "exchange; skipping",
                                symbol,
                            )
                            continue
                        exchange = str(row.exchange)
                    exchanges[symbol] = exchange
            return [
                SyncTarget(market=MarketKey.US, symbol=symbol, partition=exchange)
                for symbol, exchange in sorted(exchanges.items())
            ]
        if market == "crypto":
            sql = text(
                "SELECT market FROM public.upbit_symbol_universe"
                " WHERE is_active = TRUE AND quote_currency = 'KRW'"
                " ORDER BY market"
            )
            result = await session.execute(sql)
            markets = {row.market for row in result}
            if self._upbit_holdings_loader is not None:
                try:
                    markets.update(await self._upbit_holdings_loader())
                except Exception as exc:
                    logger.warning(
                        "Crypto daily sync: Upbit holdings union unavailable; "
                        "syncing active universe only (error_class=%s)",
                        type(exc).__name__,
                    )
            targets = [
                SyncTarget(
                    market=MarketKey.CRYPTO,
                    symbol=symbol,
                    partition=upbit_daily_candle_partition(symbol),
                )
                for symbol in sorted(markets)
            ]
            await self._seed_upbit_krw_instruments(targets)
            return targets
        raise ValueError(f"Unknown market: {market}")

    async def _seed_upbit_krw_instruments(self, targets: list[SyncTarget]) -> None:
        """Persist missing Upbit KRW spot identities before candle writes.

        The daily-candle repository deliberately remains fail-closed when an
        instrument is absent. This producer-side, idempotent seed makes that
        final guard unnecessary for selected KRW markets without weakening
        the repository contract for any other caller.
        """
        if not targets:
            return

        from sqlalchemy import text

        await self._repository.session.execute(
            text(
                "INSERT INTO public.crypto_instruments "
                "(venue, product, venue_symbol, base_asset, quote_asset, status) "
                "VALUES (:venue, :product, :venue_symbol, :base_asset, :quote_asset, :status) "
                "ON CONFLICT (venue, product, venue_symbol) DO NOTHING"
            ),
            [
                {
                    "venue": "upbit",
                    "product": "spot",
                    "venue_symbol": target.symbol,
                    "base_asset": target.symbol[4:],
                    "quote_asset": "KRW",
                    "status": "active",
                }
                for target in targets
            ],
        )
        # Commit before the per-symbol loop. A later fetch/write failure rolls
        # back its own transaction so the seed must already be durable.
        await self._commit_or_rollback()

    async def _commit_or_rollback(self) -> None:
        """Commit the repository session after a successful upsert; rollback on error.

        The session is owned by the repository and exposed via its public
        ``session`` property.
        """
        session = self._repository.session
        try:
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def _build_default_service() -> DailyCandleSyncService:
    """Build a DailyCandleSyncService wired to real dependencies.

    The repository receives a fresh AsyncSession from AsyncSessionLocal —
    the caller is responsible for closing/committing the session, but in
    cron / CLI contexts the service lives only for the duration of one
    invocation, so this is acceptable.
    """
    import app.services.brokers.upbit.client as upbit_service
    from app.core.config import settings
    from app.core.db import AsyncSessionLocal
    from app.services.brokers.kis.client import KISClient
    from app.services.brokers.toss.client import TossReadClient
    from app.services.daily_candles.kis_daily_fetcher import (
        fetch_kr_daily_unclamped,
        fetch_us_daily_unclamped,
    )
    from app.services.daily_candles.toss_daily_fetcher import fetch_daily_toss_unclamped
    from app.services.daily_candles.yahoo_us_fallback import (
        fetch_us_daily_yahoo_fallback,
    )

    session = AsyncSessionLocal()
    kis = KISClient()
    toss: TossReadClient | None = None
    toss_lock = asyncio.Lock()
    toss_error: Exception | None = None

    async def _kr(*, code: str, n: int) -> pd.DataFrame:
        return await fetch_kr_daily_unclamped(kis=kis, code=code, n=n)

    async def _us(*, symbol: str, exchange_code: str, n: int) -> pd.DataFrame:
        return await fetch_us_daily_unclamped(
            kis=kis, symbol=symbol, exchange_code=exchange_code, n=n
        )

    async def _yahoo(*, symbol: str, n: int) -> list[YahooFallbackRow]:
        return await fetch_us_daily_yahoo_fallback(symbol=symbol, n=n)

    async def _upbit(*, market: str, days: int) -> pd.DataFrame:
        return await upbit_service.fetch_ohlcv(market=market, days=days, period="day")

    async def _upbit_holdings() -> set[str]:
        held_markets = set()
        for row in await upbit_service.fetch_my_coins():
            currency = row.get("currency")
            if (
                not isinstance(currency, str)
                or not currency.strip()
                or currency == "KRW"
            ):
                continue
            try:
                balance = Decimal(str(row.get("balance")))
                locked = Decimal(str(row.get("locked")))
            except InvalidOperation:
                continue
            if not all(
                amount.is_finite() and amount >= 0 for amount in (balance, locked)
            ):
                continue
            if balance > 0 or locked > 0:
                held_markets.add(to_upbit_symbol(currency))
        if not held_markets:
            return set()
        krw_markets = await upbit_service.fetch_all_market_codes(fiat="KRW")
        return held_markets.intersection(
            market
            for market in krw_markets
            if isinstance(market, str) and market.startswith("KRW-")
        )

    async def _toss(*, symbol: str, n: int) -> pd.DataFrame:
        nonlocal toss, toss_error
        if toss is None:
            async with toss_lock:
                if toss is None:
                    if toss_error is not None:
                        raise toss_error
                    try:
                        toss = TossReadClient.from_settings()
                    except Exception as exc:
                        toss_error = exc
                        raise
        return await fetch_daily_toss_unclamped(symbol=symbol, n=n, client=toss)

    async def _close_toss() -> None:
        if toss is not None:
            await toss.aclose()

    async def _us_holdings() -> list[tuple[str, str | None]]:
        """Held US symbols for the target union (KIS + manual holdings).

        Each pair is ``(raw_symbol, exchange_or_None)``; ``exchange_or_None``
        comes from the KIS holdings row (``ovrs_excg_cd``) and falls back to
        the universe lookup in ``_resolve_universe``. A failed loader leg is
        additive-only: the universe targets still sync.
        """
        from app.models.manual_holdings import MarketType
        from app.services.manual_holdings_service import ManualHoldingsService

        pairs: list[tuple[str, str | None]] = []
        try:
            for row in await kis.fetch_my_us_stocks():
                pairs.append(
                    (
                        str(row.get("ovrs_pdno") or ""),
                        row.get("ovrs_excg_cd"),
                    )
                )
        except Exception:
            logger.warning(
                "US daily sync: KIS holdings fetch failed; universe targets only",
                exc_info=True,
            )
        try:
            manual = await ManualHoldingsService(session).get_holdings_by_user(
                user_id=1, market_type=MarketType.US
            )
            pairs.extend((str(holding.ticker or ""), None) for holding in manual)
        except Exception:
            # A failed statement aborts the shared transaction; roll back so
            # the per-symbol exchange lookups in _resolve_universe still work.
            await session.rollback()
            logger.warning(
                "US daily sync: manual holdings fetch failed; continuing",
                exc_info=True,
            )
        return pairs

    async def _build_indicators(
        market: str, symbols: list[str] | None, horizon_bars: int
    ) -> int:
        from app.core.config import settings

        if not settings.daily_indicators_refresh_enabled:
            logger.info(
                "DAILY_INDICATORS_REFRESH_ENABLED=false 설정으로 일봉 지표 갱신을 건너뜁니다."
            )
            return 0

        from app.services.daily_indicators import (
            refresh_daily_indicators,
            settled_sessions,
        )

        now = datetime.now(UTC)
        if market != "kr" and market != "us":
            raise ValueError(f"unsupported daily indicator market {market!r}")
        days = settled_sessions(market, 1, now=now)
        if not days:
            return 0
        try:
            inserted = await refresh_daily_indicators(
                session,
                market,
                days[0],
                symbols=symbols,
                now=now,
                us_horizon=horizon_bars,
            )
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        return inserted

    return DailyCandleSyncService(
        indicator_builder=_build_indicators,
        repository=DailyCandlesRepository(
            session=session, batch_id=f"daily-sync-{uuid4().hex}"
        ),
        kis_kr_fetcher=_kr,
        kis_us_fetcher=_us,
        yahoo_us_fetcher=_yahoo,
        upbit_crypto_fetcher=_upbit,
        toss_kr_fetcher=_toss if settings.toss_api_enabled else None,
        toss_us_fetcher=_toss if settings.toss_api_enabled else None,
        us_holdings_loader=_us_holdings,
        upbit_holdings_loader=_upbit_holdings,
        close_callbacks=[
            session.close,
            kis.close,
            _close_toss,
        ],
    )
