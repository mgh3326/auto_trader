"""Collect closed Upbit KRW one-minute candles into the shared crypto table."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta, timezone
from decimal import Decimal, InvalidOperation

from sqlalchemy import column, func, select, table, text

from app.core.symbol import to_upbit_symbol
from app.services.minute_candles.repository import (
    MinuteCandleRow,
    MinuteCandlesRepository,
)
from app.services.minute_candles.upbit_public import (
    PAGE_SIZE,
    Candle,
    UpbitMinutePublicData,
)

KST = timezone(timedelta(hours=9))
SOURCE = "upbit_rest_1m"
FIXED_MARKETS = frozenset({"KRW-BTC", "KRW-XRP", "KRW-ETH"})
MAX_TOP_N = 100
MAX_PAGES_PER_MARKET = 8
CANDLE_FINALIZATION_DELAY = timedelta(seconds=62)
MAX_CONCURRENT_MARKETS = 4
MINUTE = timedelta(minutes=1)
_COVERAGE = table(
    "upbit_minute_collection_coverage",
    column("market"),
    column("covered_until"),
    schema="public",
)


@dataclass(frozen=True, slots=True)
class MarketResult:
    market: str
    status: str
    rows: int | None
    new: int | None
    error: str | None = None
    pages: int = 0
    reached_boundary: bool = False
    pending_gap: tuple[datetime, datetime] | None = None


@dataclass(frozen=True, slots=True)
class CollectionResult:
    targets: tuple[str, ...]
    held_markets: tuple[str, ...]
    fixed_markets: tuple[str, ...]
    top_markets: tuple[str, ...]
    top_n: int
    markets: tuple[MarketResult, ...]
    selection_error: str | None = None

    @property
    def errors(self) -> int:
        return sum(item.status == "error" for item in self.markets) + int(
            self.selection_error is not None
        )


@dataclass(frozen=True, slots=True)
class _PageWalk:
    rows: list[tuple[Candle, datetime]]
    pages: int
    reached_boundary: bool
    pending_gap: tuple[datetime, datetime] | None
    incomplete: bool
    coverage: tuple[datetime, datetime] | None = None


def configured_top_n(value: int | None = None) -> int:
    raw = (
        value
        if value is not None
        else int(os.getenv("UPBIT_MINUTE_CANDLE_TOP_N", "20"))
    )
    if isinstance(raw, bool) or raw < 0:
        raise ValueError("top_n must be a non-negative integer")
    return min(raw, MAX_TOP_N)


def select_targets(
    held_markets: set[str], top_markets: list[str], top_n: int
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    effective = configured_top_n(top_n)
    held = {m for m in held_markets if m.startswith("KRW-")}
    selected_top = tuple(dict.fromkeys(m for m in top_markets if m.startswith("KRW-")))[
        :effective
    ]
    return (
        tuple(sorted(held | FIXED_MARKETS | set(selected_top))),
        tuple(sorted(held)),
        selected_top,
    )


async def _default_held_markets() -> set[str]:
    """Reuse the existing Upbit balance read path for held-market membership."""
    from app.services.brokers.upbit.client import fetch_all_market_codes, fetch_my_coins

    held: set[str] = set()
    for row in await fetch_my_coins():
        currency = row.get("currency")
        if not isinstance(currency, str) or not currency.strip() or currency == "KRW":
            continue
        try:
            balance = Decimal(str(row.get("balance")))
            locked = Decimal(str(row.get("locked")))
        except InvalidOperation:
            continue
        if all(v.is_finite() and v >= 0 for v in (balance, locked)) and (
            balance > 0 or locked > 0
        ):
            held.add(to_upbit_symbol(currency))
    if not held:
        return set()
    markets = await fetch_all_market_codes(fiat="KRW")
    return held.intersection(
        m for m in markets if isinstance(m, str) and m.startswith("KRW-")
    )


def _kst_day_start(now: datetime) -> datetime:
    local = now.astimezone(KST)
    return datetime.combine(local.date(), time.min, tzinfo=KST).astimezone(UTC)


def _latest_eligible_open(now: datetime) -> datetime:
    return (now - CANDLE_FINALIZATION_DELAY).replace(second=0, microsecond=0)


def _walk_rows(
    data: UpbitMinutePublicData,
    market: str,
    now: datetime,
    *,
    after: datetime | None = None,
):
    start = _kst_day_start(now)
    checkpoint = after.astimezone(UTC) if after is not None else None
    cursor = now.astimezone(UTC)
    if checkpoint is not None:
        page_window = timedelta(minutes=MAX_PAGES_PER_MARKET * PAGE_SIZE)
        if cursor - checkpoint > page_window:
            # Upbit pages backward, so cap the first run to the oldest window.
            cursor = checkpoint + page_window
    walked_until = min(cursor, _latest_eligible_open(now) + MINUTE)
    # A new collector starts with a short overlap so a run at midnight can
    # still capture the previous day's final closed minutes. Existing
    # checkpoints are retained across midnight and bound the walk directly.
    lower_bound = checkpoint or (start - timedelta(minutes=3))
    by_time: dict[datetime, tuple[Candle, datetime]] = {}
    reached_bound = False
    page = None
    pages = 0
    for _ in range(MAX_PAGES_PER_MARKET):
        page = data.candles(market, cursor)
        pages += 1
        if not page.candles:
            break
        stamps = [row.time_utc for row in page.candles]
        if max(stamps) >= cursor:
            raise ValueError("Upbit page is not strictly before its to cursor")
        for candle in page.candles:
            if (
                candle.time_utc >= lower_bound
                and (checkpoint is None or candle.time_utc > checkpoint)
                and candle.time_utc + CANDLE_FINALIZATION_DELAY <= now
            ):
                by_time[candle.time_utc] = (candle, page.received_at)
        oldest = min(stamps)
        if checkpoint is not None and oldest <= checkpoint:
            reached_bound = True
            break
        if oldest <= lower_bound:
            reached_bound = True
            break
        if len(page.candles) < PAGE_SIZE:
            break
        cursor = oldest
    page_cap_hit = bool(
        not reached_bound
        and pages == MAX_PAGES_PER_MARKET
        and page is not None
        and len(page.candles) >= PAGE_SIZE
    )
    covered_from = checkpoint + MINUTE if checkpoint is not None else lower_bound
    pending_gap = None
    coverage = None
    if page_cap_hit and page is not None:
        oldest_unread_bound = min(row.time_utc for row in page.candles)
        gap_end = oldest_unread_bound - MINUTE
        if covered_from <= gap_end:
            pending_gap = (covered_from, gap_end)
    elif covered_from < walked_until:
        # A lower boundary hit or an exhausted REST page completes the walk.
        # Publish only this walk's interval. Existing receipts retain their bounds.
        coverage = (covered_from, walked_until)
    return _PageWalk(
        [by_time[key] for key in sorted(by_time)],
        pages,
        reached_bound,
        pending_gap,
        page_cap_hit,
        coverage,
    )


def _rows_for_current_day(
    data: UpbitMinutePublicData,
    market: str,
    now: datetime,
    *,
    after: datetime | None = None,
):
    return _walk_rows(data, market, now, after=after).rows


async def collect_upbit_minute_candles(
    *,
    session=None,
    data: UpbitMinutePublicData | None = None,
    held_markets_loader: Callable[[], Awaitable[set[str]]] | None = None,
    now: datetime | None = None,
    top_n: int | None = None,
    dry_run: bool = True,
) -> CollectionResult:
    """Collect one KST calendar day; dry-run never creates a DB session."""
    data = data or UpbitMinutePublicData()
    current = (now or datetime.now(UTC)).astimezone(UTC)
    effective_top_n = configured_top_n(top_n)
    selection_error = None
    try:
        available = data.markets()
        top_markets = data.top_by_trade_value(available, effective_top_n)
    except Exception as exc:
        available, top_markets = [], []
        selection_error = type(exc).__name__

    loader = held_markets_loader or _default_held_markets
    try:
        held = await loader()
    except Exception as exc:
        held = set()
        selection_error = selection_error or f"held_markets:{type(exc).__name__}"

    targets, held_sorted, top_selected = select_targets(
        held, top_markets, effective_top_n
    )
    repo = None
    if not dry_run:
        if session is None:
            raise ValueError("session is required when dry_run is false")
        repo = MinuteCandlesRepository(session=session)
        await session.execute(
            text(
                "INSERT INTO public.crypto_instruments "
                "(venue, product, venue_symbol, base_asset, quote_asset, status) "
                "VALUES (:venue, :product, :venue_symbol, :base_asset, :quote_asset, 'active') "
                "ON CONFLICT (venue, product, venue_symbol) DO NOTHING"
            ),
            [
                {
                    "venue": "upbit",
                    "product": "spot",
                    "venue_symbol": market,
                    "base_asset": market[4:],
                    "quote_asset": "KRW",
                }
                for market in targets
            ],
        )
        await session.commit()

    instrument_ids: dict[str, int] = {}
    latest_by_market: dict[str, datetime | None] = {}
    market_errors: dict[str, str] = {}
    for market in targets:
        try:
            latest_at = None
            if repo is not None:
                from app.models.crypto_candles import CryptoCandle1m
                from app.models.crypto_instruments import CryptoInstrument

                instrument_result = await session.execute(
                    select(CryptoInstrument.id).where(
                        CryptoInstrument.venue == "upbit",
                        CryptoInstrument.product == "spot",
                        CryptoInstrument.venue_symbol == market,
                    )
                )
                instrument_ids[market] = int(instrument_result.scalar_one())
                candle_checkpoint = (
                    select(func.max(CryptoCandle1m.time))
                    .where(
                        CryptoCandle1m.instrument_id == instrument_ids[market],
                        CryptoCandle1m.source == SOURCE,
                    )
                    .scalar_subquery()
                )
                checkpoint = candle_checkpoint
                if market in FIXED_MARKETS:
                    coverage_checkpoint = (
                        select(func.max(_COVERAGE.c.covered_until) - MINUTE)
                        .where(_COVERAGE.c.market == market)
                        .scalar_subquery()
                    )
                    # A certified no-trade tail advances the walk even without rows.
                    checkpoint = func.coalesce(coverage_checkpoint, candle_checkpoint)
                latest_result = await session.execute(select(checkpoint))
                latest_at = latest_result.scalar_one_or_none()
            latest_by_market[market] = latest_at
        except Exception as exc:
            if session is not None and not dry_run:
                await session.rollback()
            market_errors[market] = (
                f"HTTP_{exc.status_code}"
                if hasattr(exc, "status_code") and exc.status_code is not None
                else type(exc).__name__
            )

    market_semaphore = asyncio.Semaphore(MAX_CONCURRENT_MARKETS)

    async def fetch_market(market: str) -> _PageWalk:
        latest_at = latest_by_market[market]
        latest_closed_at = _latest_eligible_open(current)
        if latest_at is not None and latest_at.astimezone(UTC) >= latest_closed_at:
            return _PageWalk([], 0, True, None, False)
        async with market_semaphore:
            return await asyncio.to_thread(
                _walk_rows, data, market, current, after=latest_at
            )

    fetchable = [market for market in targets if market not in market_errors]

    async def fetch_market_result(market: str) -> tuple[str, _PageWalk | Exception]:
        try:
            return market, await fetch_market(market)
        except Exception as exc:
            return market, exc

    market_tasks = [
        asyncio.create_task(fetch_market_result(market)) for market in fetchable
    ]
    results_by_market: dict[str, MarketResult] = {
        market: MarketResult(market, "error", None, None, error)
        for market, error in market_errors.items()
    }
    for completed in asyncio.as_completed(market_tasks):
        market, outcome = await completed
        if isinstance(outcome, Exception):
            error = (
                f"HTTP_{outcome.status_code}"
                if hasattr(outcome, "status_code") and outcome.status_code is not None
                else type(outcome).__name__
            )
            results_by_market[market] = MarketResult(market, "error", None, None, error)
            continue
        try:
            walk = outcome
            rows = walk.rows
            new_rows = 0 if repo is not None else None
            if repo is not None and rows and not walk.incomplete:
                new_rows = await repo.insert_rows(
                    rows=[
                        MinuteCandleRow(
                            instrument_id=instrument_ids[market],
                            time_utc=candle.time_utc,
                            open=candle.open,
                            high=candle.high,
                            low=candle.low,
                            close=candle.close,
                            base_volume=candle.base_volume,
                            quote_volume=candle.quote_volume,
                            is_closed=True,
                            source=SOURCE,
                            source_event_at=received_at,
                        )
                        for candle, received_at in rows
                    ]
                )
            if (
                repo is not None
                and walk.coverage is not None
                and market in FIXED_MARKETS
            ):
                covered_from, covered_until = walk.coverage
                await session.execute(
                    text("""INSERT INTO public.upbit_minute_collection_coverage
                        (market, covered_from, covered_until, completed_at)
                        VALUES (:market, :covered_from, :covered_until, clock_timestamp())
                        ON CONFLICT (market, covered_from, covered_until) DO NOTHING"""),
                    {
                        "market": market,
                        "covered_from": covered_from,
                        "covered_until": covered_until,
                    },
                )
            if repo is not None and not walk.incomplete:
                await session.commit()
            results_by_market[market] = MarketResult(
                market,
                "error" if walk.incomplete else "ok",
                len(rows),
                new_rows,
                f"page_limit_{MAX_PAGES_PER_MARKET}_gap" if walk.incomplete else None,
                pages=walk.pages,
                reached_boundary=walk.reached_boundary,
                pending_gap=walk.pending_gap,
            )
        except Exception as exc:
            if session is not None and not dry_run:
                await session.rollback()
            error = (
                f"HTTP_{exc.status_code}"
                if hasattr(exc, "status_code") and exc.status_code is not None
                else type(exc).__name__
            )
            results_by_market[market] = MarketResult(market, "error", None, None, error)

    results = [results_by_market[market] for market in targets]

    return CollectionResult(
        targets=targets,
        held_markets=held_sorted,
        fixed_markets=tuple(sorted(FIXED_MARKETS)),
        top_markets=top_selected,
        top_n=effective_top_n,
        markets=tuple(results),
        selection_error=selection_error,
    )
