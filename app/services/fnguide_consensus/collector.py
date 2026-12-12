"""Fetch and parse orchestration for the FnGuide collector (hk 6508).

No database access here: the caller supplies ``on_parsed`` to persist each page as
soon as it completes. Pages are not retained, so memory stays bounded and a run
cut short keeps every page already written. A failed fetch or a rejected page is a
:class:`PageFailure` with a closed kind and is never stored, so a later same-day
rerun can still fill it.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from app.services.fnguide_consensus.client import (
    MAX_CONCURRENCY,
    FetchError,
    FnguideClient,
)
from app.services.fnguide_consensus.parser import (
    PAGES,
    PageRejected,
    ParsedPage,
    parse_page,
)

PageSink = Callable[[ParsedPage], Awaitable[None]]
MAX_CONSECUTIVE_NETWORK_FAILURES = 5
DEFAULT_PAGE_TIMEOUT_SECONDS = 60.0


class SinkAborted(RuntimeError):
    """The sink gave up (for example after consecutive write failures).

    ``partial`` carries the :class:`CollectResult` gathered before the abort, so the
    caller can still report it. The pending fetch tasks are cancelled, so a database
    outage stops the scraping instead of running out the clock.
    """

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason
        self.partial: CollectResult | None = None


@dataclass(frozen=True)
class PageFailure:
    symbol: str
    page: str
    kind: str
    http_status: int | None = None
    error_class: str | None = None


@dataclass
class CollectResult:
    summaries: list[dict[str, Any]] = field(default_factory=list)
    failures: list[PageFailure] = field(default_factory=list)
    aborted: str | None = None


def summarize_page(parsed: ParsedPage) -> dict[str, Any]:
    return {
        "symbol": parsed.symbol,
        "page": parsed.page,
        "company_name": parsed.company_name,
        "status": parsed.status,
        "reason": parsed.reason,
        "statement_facts": len(parsed.statements),
        "estimate_facts": len(parsed.estimates),
        "report_rows": parsed.report_count,
        "skipped_items": parsed.skipped_items,
        "unparsed_blocks": parsed.unparsed_blocks,
        "duplicate_keys": parsed.duplicate_keys,
        "derived_skipped": parsed.derived_skipped,
        "unplaced_skipped": parsed.unplaced_skipped,
        "unmapped_sections": parsed.unmapped_sections,
    }


def validate_pages(pages: Iterable[str]) -> tuple[str, ...]:
    chosen = tuple(dict.fromkeys(p.strip() for p in pages if p.strip()))
    if not chosen:
        raise ValueError("at least one page is required")
    unknown = [p for p in chosen if p not in PAGES]
    if unknown:
        raise ValueError(f"unsupported pages: {', '.join(unknown)}")
    return chosen


async def _collect_one(
    client: FnguideClient,
    symbol: str,
    page: str,
    observed_date: date,
    page_timeout: float,
) -> ParsedPage | PageFailure:
    try:
        async with asyncio.timeout(page_timeout):
            fetched = await client.fetch_page(page, symbol)
    except FetchError as error:
        return PageFailure(
            symbol=symbol,
            page=page,
            kind=error.kind,
            http_status=error.status,
            error_class=type(error).__name__,
        )
    except TimeoutError:
        return PageFailure(
            symbol=symbol,
            page=page,
            kind="timeout",
            error_class="TimeoutError",
        )
    except Exception as error:  # noqa: BLE001 - one bad page must not abort the run; kind only
        return PageFailure(
            symbol=symbol,
            page=page,
            kind="unexpected",
            error_class=type(error).__name__,
        )
    try:
        return parse_page(
            fetched.text,
            symbol=symbol,
            page=page,
            observed_date=observed_date,
            fetched_at=fetched.fetched_at,
            source_url=fetched.url,
        )
    except PageRejected as rejected:
        return PageFailure(
            symbol=symbol,
            page=page,
            kind=rejected.kind,
            error_class=type(rejected).__name__,
        )
    except Exception as error:  # noqa: BLE001 - closed kind only; never echo parser text
        return PageFailure(
            symbol=symbol,
            page=page,
            kind="parse_error",
            error_class=type(error).__name__,
        )


async def collect_pages(
    client: FnguideClient,
    symbols: Iterable[str],
    pages: tuple[str, ...],
    observed_date: date,
    on_parsed: PageSink | None = None,
    *,
    page_timeout: float = DEFAULT_PAGE_TIMEOUT_SECONDS,
    max_in_flight: int = MAX_CONCURRENCY,
) -> CollectResult:
    """Fetch and parse pages, stopping on a sustained network outage.

    Each fetch has one wall-clock page deadline that covers request pacing and
    retries. The caller's sink persists parsed pages as they complete.
    """
    if not math.isfinite(page_timeout) or page_timeout <= 0:
        raise ValueError("page_timeout must be finite and > 0")
    if not 1 <= max_in_flight <= MAX_CONCURRENCY:
        raise ValueError(f"max_in_flight must be between 1 and {MAX_CONCURRENCY}")
    work = iter((symbol, page) for symbol in symbols for page in pages)
    completions: asyncio.Queue[tuple[int, ParsedPage | PageFailure | None]] = (
        asyncio.Queue()
    )
    acknowledgements = [asyncio.Event() for _ in range(max_in_flight)]

    async def worker(worker_id: int) -> None:
        while True:
            try:
                symbol, page = next(work)
            except StopIteration:
                await completions.put((worker_id, None))
                return
            outcome = await _collect_one(
                client, symbol, page, observed_date, page_timeout
            )
            await completions.put((worker_id, outcome))
            await acknowledgements[worker_id].wait()
            acknowledgements[worker_id].clear()

    tasks = [
        asyncio.create_task(worker(worker_id)) for worker_id in range(max_in_flight)
    ]
    result = CollectResult()
    consecutive_network_failures = 0
    workers_done = 0
    try:
        while workers_done < max_in_flight and result.aborted is None:
            worker_id, outcome = await completions.get()
            if outcome is None:
                workers_done += 1
                continue
            if isinstance(outcome, PageFailure):
                result.failures.append(outcome)
                if outcome.kind in {"transport", "timeout"}:
                    consecutive_network_failures += 1
                    if consecutive_network_failures >= MAX_CONSECUTIVE_NETWORK_FAILURES:
                        result.aborted = "consecutive_network_failures"
                else:
                    consecutive_network_failures = 0
            else:
                consecutive_network_failures = 0
                result.summaries.append(summarize_page(outcome))
                if on_parsed is not None:
                    try:
                        await on_parsed(outcome)
                    except SinkAborted as aborted:
                        aborted.partial = result
                        raise
            if result.aborted is None:
                acknowledgements[worker_id].set()
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    return result
