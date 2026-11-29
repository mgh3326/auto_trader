"""Write NewsQuantified records into market_events (hk 7188).

All writes go through :class:`MarketEventsRepository`; this module has no SQL.

Idempotency and revisions (the hk 6513 path):

* A record's canonical payload hash is compared with the newest row in
  ``market_event_revisions``. Equal → no event, value or revision write.
* Different (reactions fill in over time) → one revision is appended and the
  current row and its values are replaced.
* An observation older than the newest revision never overwrites it.
* Each value is stamped with when it was first seen; an unchanged value keeps
  that time across later revisions.
* A page whose timezone check fails stores null instants; the same record read
  later on a passing page is upgraded by a revision, never the reverse.
* One advisory lock serializes compare-and-append between concurrent runs; rows
  are committed in chunks, so an interrupted run is simply repeated.

Partition state (``benzinga`` / ``news_reaction`` / ``us`` per event date):

* ``succeeded`` only for an unfiltered read that stored at least one row for the
  date. A ``pending`` row is never written: it would read as stuck forever.
* An unfiltered read is a full read of its window. A date it stored nothing for
  is not complete, so no row is created for it; a stale non-``succeeded`` row
  from an earlier failed read is deleted instead, so a later full read
  supersedes the failure. A ``succeeded`` row is left alone.
* A symbol-filtered read covers only a subset of the day. It writes no partition
  state, on success or failure: a complete day stays complete, a failed day
  stays as it was.
* A failed unfiltered read or write records a closed failure on the window's
  dates.

Nothing is skipped for being ``succeeded``: every run re-reads its window.

The client, repository and session are injectable, so the rules are testable
without a database (``db=None`` skips commit and rollback).
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any, Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.benzinga_calendars.ingestion import dates_in_range
from app.services.benzinga_http import (
    BenzingaContractError,
    BenzingaHTTPError,
    BenzingaTransportError,
    redact_token,
)
from app.services.benzinga_news_quantified.normalizer import (
    CATEGORY,
    MARKET,
    SOURCE,
    NormalizedNews,
    RowRejected,
    TimezoneCheck,
    check_page_timezone,
    normalize_news_row,
    with_observed_times,
)
from app.services.market_events.repository import (
    CollectionFailure,
    MarketEventsRepository,
)

logger = logging.getLogger(__name__)

BACKFILL_WINDOW_DAYS = 7
WRITE_CHUNK_ROWS = 200
#: One transaction-scoped lock for the whole writer: a per-article lock would
#: take thousands of entries of the shared lock table in one transaction.
WRITER_LOCK_KEY = "*writer*"

STATUS_SUCCEEDED = "succeeded"
STATUS_FAILED = "failed"

STOP_EMPTY_WINDOW = "empty_window"
STOP_DAYS_EXHAUSTED = "days_exhausted"
STOP_FAILED = "failed"


class NewsFetcher(Protocol):
    async def fetch_pages(
        self, *, from_date: date, to_date: date, symbols: Sequence[str] = ()
    ) -> list[list[dict[str, Any]]]: ...


@dataclass
class WindowResult:
    from_date: date
    to_date: date
    status: str = STATUS_SUCCEEDED
    rows_fetched: int = 0
    rows_usable: int = 0
    written: int = 0
    unchanged: int = 0
    stale_skipped: int = 0
    out_of_scope: int = 0
    rejected: dict[str, int] = field(default_factory=dict)
    duplicates: int = 0
    duplicate_conflicts: int = 0
    outside_window: int = 0
    pages: int = 0
    pages_timezone_untrusted: int = 0
    #: ``NewsSess=Main`` rows checked, and those outside the XNYS session, by
    #: Eastern offset (``EST`` / ``EDT``).
    main_rows: dict[str, int] = field(default_factory=dict)
    main_rows_outside_session: dict[str, int] = field(default_factory=dict)
    first_outside_session: str | None = None
    oldest_event_date: date | None = None
    error: str | None = None

    def summary(self) -> dict[str, Any]:
        out = asdict(self)
        for key in ("from_date", "to_date", "oldest_event_date"):
            out[key] = out[key].isoformat() if out[key] else None
        return out


@dataclass
class BackfillResult:
    windows: list[WindowResult]
    stopped_reason: str
    oldest_date_queried: date
    oldest_date_with_data: date | None


def _failure_code(exc: Exception) -> CollectionFailure | None:
    """The closed v2 code of a provider failure; ``None`` for anything else."""
    if isinstance(exc, BenzingaTransportError):
        if str(exc).startswith("benzinga timeout"):
            return CollectionFailure.TIMEOUT
        return CollectionFailure.TRANSPORT
    if isinstance(exc, BenzingaHTTPError):
        if exc.status_code == 429:
            return CollectionFailure.QUOTA
        if exc.status_code >= 500:
            return CollectionFailure.HTTP_5XX
        if exc.status_code >= 400:
            return CollectionFailure.HTTP_4XX
        return CollectionFailure.BAD_RESPONSE
    if isinstance(exc, BenzingaContractError):
        return CollectionFailure.BAD_RESPONSE
    return None


def _record_check(result: WindowResult, page: int, check: TimezoneCheck) -> None:
    for regime, count in check.main_rows.items():
        result.main_rows[regime] = result.main_rows.get(regime, 0) + count
    if check.trusted:
        return
    result.pages_timezone_untrusted += 1
    for regime, count in check.outside_session.items():
        result.main_rows_outside_session[regime] = (
            result.main_rows_outside_session.get(regime, 0) + count
        )
    result.first_outside_session = result.first_outside_session or check.first_outside
    logger.warning(
        "benzinga news_reaction timezone check failed (window %s..%s, page %d): "
        "%d of %d Main rows outside 09:30-16:00 ET of a trading day read as UTC "
        "(first PUBt %s); this page's instants are left null",
        result.from_date,
        result.to_date,
        page,
        sum(check.outside_session.values()),
        sum(check.main_rows.values()),
        check.first_outside,
    )


def _normalize(
    pages: list[list[dict[str, Any]]],
    *,
    observed_at: datetime,
    result: WindowResult,
) -> dict[str, NormalizedNews]:
    """Normalize and de-duplicate one window's pages by event identity.

    Pages shift while new items arrive, so one record can be read twice. Two
    different records for one identity are resolved the same way on every read
    (newest ``created``, then hash), so a re-read cannot flap between them; of
    two copies of one record, the one from a passing page wins.
    """
    rejected: Counter[str] = Counter()
    kept: dict[str, NormalizedNews] = {}
    for page_index, page in enumerate(pages):
        check = check_page_timezone(page)
        _record_check(result, page_index, check)
        for row in page:
            try:
                item = normalize_news_row(
                    row,
                    first_received_at=observed_at,
                    fetched_at=observed_at,
                    zone_trusted=check.trusted,
                )
            except RowRejected as exc:
                rejected[exc.reason] += 1
                continue
            if item is None:
                result.out_of_scope += 1
                continue
            result.rows_usable += 1
            key = item.event["source_event_id"]
            previous = kept.get(key)
            if previous is None:
                kept[key] = item
                continue
            result.duplicates += 1
            if previous.record_hash != item.record_hash:
                result.duplicate_conflicts += 1
            if (item.created, item.record_hash, item.zone_trusted) > (
                previous.created,
                previous.record_hash,
                previous.zone_trusted,
            ):
                kept[key] = item
    result.rejected = dict(sorted(rejected.items()))
    return kept


async def _commit(db: AsyncSession | None) -> None:
    if db is not None:
        await db.commit()


async def _lock_writer(repository: MarketEventsRepository) -> None:
    await repository.lock_revision_identity(
        source=SOURCE,
        category=CATEGORY,
        market=MARKET,
        source_event_id=WRITER_LOCK_KEY,
    )


async def _write_chunk(
    repository: MarketEventsRepository,
    chunk: Sequence[NormalizedNews],
    *,
    observed_at: datetime,
) -> Counter[str]:
    counts: Counter[str] = Counter()
    await _lock_writer(repository)
    for item in chunk:
        identity = {
            "source": SOURCE,
            "category": CATEGORY,
            "market": MARKET,
            "source_event_id": item.event["source_event_id"],
        }
        latest = await repository.latest_revision(**identity)
        if latest is not None:
            if latest.content_hash in (item.content_hash, item.record_hash):
                counts["unchanged"] += 1
                continue
            if latest.observed_at > observed_at:
                counts["stale_skipped"] += 1
                continue
        event, values = with_observed_times(
            item,
            previous_payload=None if latest is None else latest.raw_payload_json,
            observed_at=observed_at,
        )
        appended = await repository.append_revision(
            **identity,
            content_hash=item.content_hash,
            observed_at=observed_at,
            provider_created_at=event["provider_created_at"],
            raw_payload_json=event["raw_payload_json"],
        )
        if not appended:
            raise RuntimeError(
                f"revision for {event['source_event_id']} was not recorded"
            )
        await repository.upsert_event_with_values(event, values, replace_values=True)
        counts["written"] += 1
    return counts


async def _record_failure(
    repository: MarketEventsRepository,
    dates: Sequence[date],
    *,
    filtered: bool,
    error: str | None = None,
    failure_code: CollectionFailure | None = None,
) -> None:
    # A failed subset read says nothing about any day, complete or not: it
    # writes no partition state.
    if filtered:
        return
    await _lock_writer(repository)
    for day in dates:
        partition = await repository.get_or_create_partition(
            source=SOURCE, category=CATEGORY, market=MARKET, partition_date=day
        )
        if failure_code is not None:
            await repository.mark_partition_failed(partition, failure_code=failure_code)
        else:
            await repository.mark_partition_failed(partition, error=error)


async def _record_success(
    repository: MarketEventsRepository,
    counts_by_date: Counter[date],
    dates: Sequence[date],
) -> None:
    """Settle the dates of an unfiltered read of its whole window.

    A date with stored rows is ``succeeded``. A date without any is not complete:
    a stale non-``succeeded`` row from an earlier failed read is deleted so it
    cannot read as failed forever. No row is created for it, and a ``succeeded``
    row is left alone.
    """
    await _lock_writer(repository)
    for day in dates:
        if counts_by_date[day]:
            partition = await repository.get_or_create_partition(
                source=SOURCE, category=CATEGORY, market=MARKET, partition_date=day
            )
            await repository.mark_partition_succeeded(
                partition, event_count=counts_by_date[day]
            )
            continue
        stale = await repository.find_partition(
            source=SOURCE, category=CATEGORY, market=MARKET, partition_date=day
        )
        if stale is not None and stale.status != STATUS_SUCCEEDED:
            await repository.delete_partition(stale)


async def ingest_news_reaction_window(
    db: AsyncSession | None,
    from_date: date,
    to_date: date,
    *,
    client: NewsFetcher,
    symbols: Sequence[str] = (),
    repo: MarketEventsRepository | None = None,
    fetched_at: datetime | None = None,
) -> WindowResult:
    """Read one date window and store it.

    A provider or write failure is returned as a ``failed`` result after the
    window's partitions record it; it never reads as an empty window.
    """
    dates = dates_in_range(from_date, to_date)  # rejects a reversed range
    repository = repo
    if repository is None:
        if db is None:
            raise ValueError("a repository or an async session is required")
        repository = MarketEventsRepository(db)
    result = WindowResult(from_date=from_date, to_date=to_date)
    filtered = bool(symbols)

    try:
        pages = await client.fetch_pages(
            from_date=from_date, to_date=to_date, symbols=symbols
        )
    except Exception as exc:
        code = _failure_code(exc)
        await _record_failure(
            repository,
            dates,
            filtered=filtered,
            failure_code=code,
            error=None if code else f"unexpected: {type(exc).__name__}",
        )
        await _commit(db)
        if code is None:
            raise
        result.status = STATUS_FAILED
        result.error = redact_token(f"{code.value}: {exc}")
        return result

    # Our clock starts when the bytes are in hand: ``first_received_at`` must
    # not claim the rows arrived before they did.
    observed_at = fetched_at or datetime.now(UTC)
    result.pages = len(pages)
    result.rows_fetched = sum(len(page) for page in pages)
    if not result.rows_fetched:
        # An empty unfiltered read is still a full read: it supersedes an
        # earlier failure on those dates. A filtered one says nothing.
        if not filtered:
            await _record_success(repository, Counter(), dates)
            await _commit(db)
        return result

    items = _normalize(pages, observed_at=observed_at, result=result)
    if not items:
        # Rows arrived and none could be stored (a format change, say): that is
        # a failure, not an empty window.
        await _record_failure(
            repository,
            dates,
            filtered=filtered,
            failure_code=CollectionFailure.UNPARSEABLE,
        )
        await _commit(db)
        result.status = STATUS_FAILED
        result.error = f"{CollectionFailure.UNPARSEABLE.value}: no usable rows"
        return result

    ordered = [items[key] for key in sorted(items)]
    counts_by_date: Counter[date] = Counter(
        item.event["event_date"] for item in ordered
    )
    result.oldest_event_date = min(counts_by_date)
    result.outside_window = sum(
        count
        for day, count in counts_by_date.items()
        if not from_date <= day <= to_date
    )

    try:
        for start in range(0, len(ordered), WRITE_CHUNK_ROWS):
            counts = await _write_chunk(
                repository,
                ordered[start : start + WRITE_CHUNK_ROWS],
                observed_at=observed_at,
            )
            await _commit(db)
            result.written += counts["written"]
            result.unchanged += counts["unchanged"]
            result.stale_skipped += counts["stale_skipped"]
        if not filtered:
            await _record_success(repository, counts_by_date, dates)
            await _commit(db)
    except Exception as exc:
        logger.exception("benzinga news_reaction write failed")
        if db is not None:
            await db.rollback()
        reason = f"storage_error: {type(exc).__name__}"
        await _record_failure(repository, dates, filtered=filtered, error=reason)
        await _commit(db)
        result.status = STATUS_FAILED
        result.error = reason
    return result


def daily_windows(from_date: date, to_date: date) -> list[tuple[date, date]]:
    """One window per day, so one failed day does not fail its neighbours."""
    return [(day, day) for day in dates_in_range(from_date, to_date)]


def backfill_windows(end_date: date, days: int) -> list[tuple[date, date]]:
    """``days`` calendar days ending at ``end_date``, newest window first.

    A window is a week, not a day: a quiet weekend or holiday for the requested
    symbols must not end the walk.
    """
    if days < 1:
        raise ValueError("days must be >= 1")
    windows: list[tuple[date, date]] = []
    remaining = days
    end = end_date
    while remaining > 0:
        size = min(BACKFILL_WINDOW_DAYS, remaining)
        start = end - timedelta(days=size - 1)
        windows.append((start, end))
        remaining -= size
        end = start - timedelta(days=1)
    return windows


async def backfill_news_reaction(
    db: AsyncSession | None,
    end_date: date,
    days: int,
    *,
    client: NewsFetcher,
    symbols: Sequence[str] = (),
    repo: MarketEventsRepository | None = None,
    clock: Callable[[], datetime] | None = None,
) -> BackfillResult:
    """Walk back week by week until the provider has nothing older.

    An unfiltered walk stops at the first window older than the newest one that
    returns no rows. A symbol-filtered walk does not: a quiet week for a few
    tickers says nothing about the history the plan serves, so it covers all
    ``days``. Either stops at the first failed window.
    """
    results: list[WindowResult] = []
    stopped = STOP_DAYS_EXHAUSTED
    for index, (start, end) in enumerate(backfill_windows(end_date, days)):
        result = await ingest_news_reaction_window(
            db,
            start,
            end,
            client=client,
            symbols=symbols,
            repo=repo,
            fetched_at=clock() if clock else None,
        )
        results.append(result)
        if result.status == STATUS_FAILED:
            stopped = STOP_FAILED
            break
        if not symbols and result.rows_fetched == 0 and index > 0:
            stopped = STOP_EMPTY_WINDOW
            break
    dated = [r.oldest_event_date for r in results if r.oldest_event_date]
    return BackfillResult(
        windows=results,
        stopped_reason=stopped,
        oldest_date_queried=results[-1].from_date,
        oldest_date_with_data=min(dated) if dated else None,
    )


__all__ = [
    "BACKFILL_WINDOW_DAYS",
    "STOP_DAYS_EXHAUSTED",
    "STOP_EMPTY_WINDOW",
    "STOP_FAILED",
    "WRITE_CHUNK_ROWS",
    "WRITER_LOCK_KEY",
    "BackfillResult",
    "NewsFetcher",
    "WindowResult",
    "backfill_news_reaction",
    "backfill_windows",
    "daily_windows",
    "ingest_news_reaction_window",
]
