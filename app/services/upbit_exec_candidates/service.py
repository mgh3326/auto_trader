"""Build (and optionally store) one Upbit candidate snapshot (hk 7356).

Reads only: stored bars, stored market_event state, stored notices and one public
orderbook GET. Nothing here places, previews, cancels or changes an order.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.upbit_exec_candidates import book as book_rules
from app.services.upbit_exec_candidates import contracts as c
from app.services.upbit_exec_candidates import events as event_rules
from app.services.upbit_exec_candidates import ranking, reader, snapshot, store
from app.services.upbit_exec_candidates.public_book import fetch_orderbooks
from app.services.upbit_market_event import MarketEventState, load_market_event_states

logger = logging.getLogger(__name__)

_MARKET = re.compile(r"^KRW-[A-Z0-9]{1,20}$")

BookFetcher = Callable[
    [Sequence[str]],
    Awaitable[tuple[dict[str, tuple[dict[str, Any], datetime]], dict[str, str]]],
]


@dataclass(frozen=True, slots=True)
class BuiltSnapshot:
    observed_at: datetime
    anchor_at: datetime
    rows: list[snapshot.CandidateRow]
    universe_size: int
    benchmark_known: bool
    notice_feed: dict[str, Any]
    warnings: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        return snapshot.envelope(
            observed_at=self.observed_at,
            anchor_at=self.anchor_at,
            rows=self.rows,
            universe_size=self.universe_size,
            notice_feed=self.notice_feed,
            benchmark_known=self.benchmark_known,
            warnings=self.warnings,
        )


def anchor_for(now: datetime) -> datetime:
    """Start of the last closed one-minute bar before ``now`` (UTC)."""
    floor = now.astimezone(UTC).replace(second=0, microsecond=0)
    return floor - timedelta(minutes=1)


def validate_limit(limit: object) -> int:
    if type(limit) is not int or not 1 <= limit <= c.MAX_LIMIT:
        raise ValueError(f"limit must be an integer from 1 to {c.MAX_LIMIT}")
    return limit


async def build_snapshot(
    session: AsyncSession,
    *,
    limit: int = c.DEFAULT_LIMIT,
    now: datetime | None = None,
    fetch_books: BookFetcher | None = None,
) -> BuiltSnapshot:
    limit = validate_limit(limit)
    observed_at = (now or datetime.now(UTC)).astimezone(UTC)
    anchor = anchor_for(observed_at)
    warnings: list[str] = []

    inputs = [
        item
        for item in await reader.load_price_inputs(session, anchor=anchor)
        if _MARKET.match(item.market)
    ]
    scores = ranking.score(inputs)
    bench = scores.get(c.BENCHMARK_MARKET)
    benchmark_known = bench is not None and all(
        value is not None for value in bench.returns_pct.values()
    )
    if not benchmark_known:
        warnings.append("benchmark_unknown")
    candidates = ranking.select_candidates(scores, limit)

    market_events: dict[str, MarketEventState] = {}
    try:
        market_events = await load_market_event_states(
            session, quote_currency=c.QUOTE_CURRENCY, now=observed_at
        )
    except Exception as exc:  # noqa: BLE001 - unreadable state is unknown, not none
        await session.rollback()
        warnings.append(f"market_event_unreadable:{type(exc).__name__}")

    notices: list[event_rules.Notice] = []
    try:
        notices = await reader.load_notices(session, now=observed_at)
        newest = await reader.load_newest_notice_received_at(session, now=observed_at)
        feed = event_rules.NoticeFeed(
            state=event_rules.notice_feed_state(newest, observed_at),
            newest_received_at=newest,
        )
    except Exception as exc:  # noqa: BLE001
        await session.rollback()
        notices = []
        feed = event_rules.NoticeFeed(
            state=event_rules.NOTICE_FEED_UNREADABLE, newest_received_at=None
        )
        warnings.append(f"notices_unreadable:{type(exc).__name__}")
    if feed.state != event_rules.NOTICE_FEED_OK:
        warnings.append(f"notice_feed_{feed.state}")
    grouped = event_rules.group_notices(notices)

    previous: dict[str, list[str]] | None = None
    try:
        previous = await reader.load_previous_event_reasons(session, now=observed_at)
    except Exception as exc:  # noqa: BLE001
        await session.rollback()
        warnings.append(f"previous_snapshot_unreadable:{type(exc).__name__}")

    books: dict[str, book_rules.BookView] = {}
    if candidates:
        fetcher = fetch_books or fetch_orderbooks
        try:
            book_rows, book_errors = await fetcher(candidates)
        except Exception as exc:  # noqa: BLE001 - a failed read is book_unavailable
            book_rows = {}
            book_errors = {market: type(exc).__name__ for market in candidates}
        fallback_time = datetime.now(UTC)
        for market in candidates:
            if market in book_errors:
                books[market] = book_rules.unavailable(
                    market, fallback_time, f"read_failed:{book_errors[market]}"
                )
                continue
            row, received_at = book_rows.get(market, (None, fallback_time))
            books[market] = book_rules.judge(market, row, received_at)

    event_views = {
        market: event_rules.judge(
            market=market,
            market_event=market_events.get(market),
            notices=grouped.get(market.removeprefix("KRW-"), ()),
            feed=feed,
        )
        for market in candidates
    }
    rows = snapshot.assemble(
        candidates=candidates,
        scores=scores,
        books=books,
        events=event_views,
        previous_event_reasons=previous,
    )
    return BuiltSnapshot(
        observed_at=observed_at,
        anchor_at=anchor,
        rows=rows,
        universe_size=len(scores),
        benchmark_known=benchmark_known,
        notice_feed=feed.as_dict(),
        warnings=warnings,
    )


async def persist(session: AsyncSession, built: BuiltSnapshot, *, origin: str) -> int:
    """Store the snapshot append-only and commit; returns the snapshot id."""
    snapshot_id = await store.insert_snapshot(
        session,
        origin=origin,
        observed_at=built.observed_at,
        anchor_at=built.anchor_at,
        universe_size=built.universe_size,
        benchmark_known=built.benchmark_known,
        notice_feed=built.notice_feed,
        warnings=built.warnings,
        rows=built.rows,
    )
    await session.commit()
    return snapshot_id
