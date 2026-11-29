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
    max_pages: int,
) -> list[Any]:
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
            return [*collected.values(), *unkeyed]
        next_token = getattr(page[-1], "id", None)
        if not next_token or str(next_token) == token:
            raise FeeFeedIncomplete("activity_page_token_missing")
        token = str(next_token)
    raise FeeFeedIncomplete("activity_page_limit_exceeded")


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

    fills = await _read_newest_first(fill_page, is_older=old_fill, max_pages=max_pages)

    def old_fee(row: Any) -> bool:
        day = activity_date(getattr(row, "date", None))
        return day is not None and day < since - _FEE_MARGIN

    activities: list[Any] = []
    for activity_type in FEE_ACTIVITY_TYPES:

        async def fee_page(token: str | None, kind: str = activity_type) -> list[Any]:
            return await broker.list_account_activities(
                kind, page_token=token, page_size=PAGE_SIZE, direction="desc"
            )

        activities += await _read_newest_first(
            fee_page, is_older=old_fee, max_pages=max_pages
        )
    return FeeFeeds(since, tuple(fills), tuple(activities))
