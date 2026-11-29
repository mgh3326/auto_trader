"""Complete reads of the account's FILL, CFEE and FEE activity feeds (GET only).

A fee is attributed by what is *absent* as well as what is present, so a read
that cannot prove it reached the wanted date raises instead of returning a part.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from app.services.alpaca_paper_crypto_fee_evidence import (
    FEE_ACTIVITY_TYPES,
    activity_date,
    fill_date,
)

PAGE_SIZE = 100
MAX_PAGES = 100
#: Non-trade activities can post after their date; read this far past ``since``.
_FEE_MARGIN = timedelta(days=7)


class FeeFeedIncomplete(RuntimeError):
    """The feed could not be read back to the wanted date."""


@dataclass(frozen=True)
class FeeFeeds:
    since: date
    fills: tuple[Any, ...]
    activities: tuple[Any, ...]


async def _read_newest_first(
    fetch: Callable[[str | None], Awaitable[list[Any]]],
    *,
    is_older: Callable[[Any], bool],
    row_date: Callable[[Any], date | None],
    max_pages: int,
) -> tuple[list[Any], date | None]:
    """Page backwards until the feed ends or a whole page is older than wanted."""
    collected: dict[str, Any] = {}
    unkeyed: list[Any] = []
    token: str | None = None
    for _ in range(max_pages):
        page = list(await fetch(token) or [])
        for row in page:
            row_id = getattr(row, "id", None)
            if row_id:
                collected.setdefault(str(row_id), row)
            else:
                # Kept: the matcher treats a row it cannot identify as unknown.
                unkeyed.append(row)
        if len(page) < PAGE_SIZE or all(is_older(row) for row in page):
            return [*collected.values(), *unkeyed], None
        next_token = getattr(page[-1], "id", None)
        if not next_token or str(next_token) == token:
            raise FeeFeedIncomplete("activity_page_token_missing")
        token = str(next_token)
    rows = [*collected.values(), *unkeyed]
    dates = [row_date(row) for row in rows]
    if not dates or any(day is None for day in dates):
        raise FeeFeedIncomplete("activity_page_limit_unbounded")
    # The final full page may stop midway through its oldest date. Only claim
    # coverage from the following day, when every activity for a date is read.
    oldest_page_date = min(day for day in dates if day is not None)
    return rows, oldest_page_date + timedelta(days=1)


async def read_crypto_fee_feeds(
    broker: Any, *, since: date, max_pages: int = MAX_PAGES
) -> FeeFeeds:
    """Every fill and fee activity that can concern a fill dated ``since`` or later.

    ``broker`` is an identity-checked Alpaca paper service; only its two list
    reads are used.
    """

    async def fill_page(token: str | None) -> list[Any]:
        return await broker.list_fills(
            page_token=token, page_size=PAGE_SIZE, direction="desc"
        )

    def old_fill(row: Any) -> bool:
        day = fill_date(getattr(row, "transaction_time", None))
        return day is not None and day < since

    fills, fill_coverage = await _read_newest_first(
        fill_page,
        is_older=old_fill,
        row_date=lambda row: fill_date(getattr(row, "transaction_time", None)),
        max_pages=max_pages,
    )

    def old_fee(row: Any) -> bool:
        day = activity_date(getattr(row, "date", None))
        return day is not None and day < since - _FEE_MARGIN

    activities: list[Any] = []
    coverage_starts = [fill_coverage] if fill_coverage is not None else []
    for activity_type in FEE_ACTIVITY_TYPES:

        async def fee_page(token: str | None, kind: str = activity_type) -> list[Any]:
            return await broker.list_account_activities(
                kind, page_token=token, page_size=PAGE_SIZE, direction="desc"
            )

        rows, activity_coverage = await _read_newest_first(
            fee_page,
            is_older=old_fee,
            row_date=lambda row: activity_date(getattr(row, "date", None)),
            max_pages=max_pages,
        )
        activities += rows
        if activity_coverage is not None:
            # Fee activities may post up to seven days after a fill. Keep only
            # fill dates whose entire activity lookback is inside the read.
            coverage_starts.append(activity_coverage + _FEE_MARGIN)
    covered_since = max([since, *coverage_starts])
    return FeeFeeds(covered_since, tuple(fills), tuple(activities))
