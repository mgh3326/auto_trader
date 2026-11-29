"""Orchestrate one USD-M demo income collect run (hk 7369).

Fetches ``GET /fapi/v1/income`` pages through the injected client, keeps the
closed ``INCOME_TYPES`` set, attributes each row to a ``HoldingWindow``, and
either reports (``writer=None``, the dry-run default) or inserts through the
injected writer. The provider removed ``page`` on 2026-10-16, so paging
advances ``startTime`` to the last row's ``time``; rows are deduplicated on
``(incomeType, tranId)`` which also absorbs the inclusive-boundary overlap.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Awaitable, Callable, Sequence
from typing import Any, Protocol

from app.services.brokers.binance.futures_demo.dto import (
    FuturesDemoIncomeEntry,
    FuturesDemoIncomeResult,
)

from .attribution import attribute_entries, facts_of_entries, summarize_positions
from .store import income_row_values
from .types import (
    INCOME_TYPES,
    HoldingWindow,
    IncomeCollectReport,
    IncomeSummary,
)

DEFAULT_MAX_PAGES = 1000

#: Binance documents ``limit`` max 1000 on ``GET /fapi/v1/income``.
PROVIDER_MAX_LIMIT = 1000

#: Binance serves roughly the latest 3 months of income history; 90 days is
#: the conservative floor used only to flag that the requested range may
#: reach past what the provider still retains.
INCOME_HISTORY_RETENTION_MS = 90 * 24 * 60 * 60 * 1000


class IncomeClient(Protocol):
    """The signed read the collector needs (``get_income_history``)."""

    async def get_income_history(
        self,
        *,
        start_time_ms: int,
        end_time_ms: int | None = None,
        limit: int = 1000,
        symbol: str | None = None,
        income_type: str | None = None,
    ) -> FuturesDemoIncomeResult: ...


IncomeWriter = Callable[[Sequence[dict[str, Any]]], Awaitable[int]]


async def collect_income(
    *,
    client: IncomeClient,
    windows: Sequence[HoldingWindow],
    from_ms: int,
    to_ms: int,
    received_at: dt.datetime,
    limit: int = 1000,
    max_pages: int = DEFAULT_MAX_PAGES,
    writer: IncomeWriter | None = None,
) -> IncomeCollectReport:
    """Fetch, filter, attribute and optionally store one income window.

    ``writer=None`` is the dry-run: nothing is written and ``inserted`` is
    ``None``. A non-None ``writer`` receives the row dicts and returns the
    inserted count; the caller owns the transaction.
    """
    if from_ms > to_ms:
        raise ValueError("from_ms must not exceed to_ms")
    if received_at.tzinfo is None or received_at.utcoffset() is None:
        raise ValueError("received_at must be timezone-aware")

    kept: list[FuturesDemoIncomeEntry] = []
    skipped_by_type: dict[str, int] = {}
    seen: set[tuple[str, str]] = set()
    fetched = 0
    pages = 0
    truncated = False
    start = from_ms
    page_limit = limit

    while start <= to_ms:
        if pages >= max_pages:
            truncated = True
            break
        result = await client.get_income_history(
            start_time_ms=start, end_time_ms=to_ms, limit=page_limit
        )
        pages += 1
        page = list(result.entries)
        if not page:
            break
        for entry in page:
            key = (entry.income_type, entry.tran_id)
            if key in seen:
                continue
            seen.add(key)
            fetched += 1
            if entry.income_type in INCOME_TYPES:
                kept.append(entry)
            else:
                skipped_by_type[entry.income_type] = (
                    skipped_by_type.get(entry.income_type, 0) + 1
                )
        if len(page) < page_limit:
            break
        # Page forward by provider time. ``startTime`` is inclusive, so the
        # next page re-reads rows at ``last_t``; the tranId dedupe absorbs
        # them.
        last_t = max(entry.time_ms for entry in page)
        if last_t <= start:
            # Saturated timestamp bucket: a full page whose every row sits at
            # the inclusive cursor means more rows may share ``start`` than
            # one page holds, and stepping to ``start + 1`` would silently
            # drop them. Retry once at the provider maximum; if the bucket
            # still cannot be exhausted the run is incomplete — report
            # ``truncated`` instead of claiming clean coverage.
            if page_limit < PROVIDER_MAX_LIMIT:
                page_limit = PROVIDER_MAX_LIMIT
                continue
            truncated = True
            break
        start = last_t

    attributed = attribute_entries(kept, windows)
    matched = sum(1 for item in attributed if item.attribution == "matched")
    unattributed = len(attributed) - matched

    rows = [
        income_row_values(
            item.entry,
            signal_key=item.signal_key,
            attribution=item.attribution,
            received_at=received_at,
        )
        for item in attributed
    ]
    inserted = await writer(rows) if writer is not None else None

    summary: IncomeSummary = summarize_positions(facts_of_entries(attributed), windows)
    retention_floor_ms = to_ms - INCOME_HISTORY_RETENTION_MS
    return IncomeCollectReport(
        from_ms=from_ms,
        to_ms=to_ms,
        pages=pages,
        fetched=fetched,
        kept=len(kept),
        skipped_by_type=skipped_by_type,
        matched=matched,
        unattributed=unattributed,
        inserted=inserted,
        truncated=truncated,
        retention_floor_ms=retention_floor_ms,
        retention_limited=from_ms < retention_floor_ms,
        first_received_at=received_at,
        summary=summary,
    )
