"""Decision-time top-of-book sources (hk 7591).

Two sources, kept apart on every result:

* ``recorder_frame`` — the fillwire Upbit recorder (``research.upbit_book_replay``).
  Each frame carries the displayed best price and size on both sides, so a fill
  can be proved.
* ``stored_snapshot`` — ``public.upbit_exec_candidate_rows`` (hk 7356). It keeps
  the top prices and aggregate band depth, not the top-level size, so it can show
  that a limit crosses but never how much fills.

Both readers return the latest observation at or before the instant they are
asked for; nothing later is ever used.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from research.upbit_book_replay.records import Book, day_range, iter_market
from research.upbit_virtual_fill import contracts as c
from research.upbit_virtual_fill.model import TopBook

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

#: Recorder events after which the previously held book is no longer current.
_BREAKS = frozenset({"gap", "connected", "refused"})


def to_ns(at: datetime) -> int:
    """Integer UTC nanoseconds, the clock the recorder files use."""
    return ((at - _EPOCH) // timedelta(microseconds=1)) * 1000


def from_ns(ns: int) -> datetime:
    return _EPOCH + timedelta(microseconds=ns // 1000)


def top_from_frame(book: Book) -> TopBook:
    """Top of one recorder frame. Unreadable deeper levels leave sizes unknown."""
    received = from_ns(book.at)
    depth = book.depth()
    if depth is None:
        return TopBook(
            source=c.SOURCE_RECORDER,
            observed_at=received,
            best_bid=book.bid,
            best_ask=book.ask,
        )
    asks, bids = depth
    return TopBook(
        source=c.SOURCE_RECORDER,
        observed_at=received,
        best_bid=bids[0].price,
        best_ask=asks[0].price,
        bid_size=bids[0].qty,
        ask_size=asks[0].qty,
    )


def recorder_books_at(
    root: Path, market: str, instants: Mapping[str, datetime]
) -> tuple[dict[str, TopBook | None], list[str]]:
    """Latest recorder frame at or before each instant, in one forward pass.

    Returns ``(books by key, missing day files)``. A key maps to ``None`` when no
    frame exists at or before its instant in the reading window.
    """
    if not instants:
        return {}, []
    ordered = sorted(instants.items(), key=lambda item: item[1])
    first = ordered[0][1].astimezone(UTC).date() - timedelta(days=1)
    last = ordered[-1][1].astimezone(UTC).date()
    missing: list[str] = []
    events = iter_market(root, market, day_range(first, last), missing)
    pending = next(events, None)
    latest: Book | None = None
    out: dict[str, TopBook | None] = {}
    for key, at in ordered:
        ns = to_ns(at)
        while pending is not None and pending.at <= ns:
            if pending.kind == "book" and pending.book is not None:
                latest = pending.book
            elif pending.kind in _BREAKS:
                # Quotes seen before a break were not observed during it: only
                # a book received after the break may judge a decision.
                latest = None
            pending = next(events, None)
        out[key] = None if latest is None else top_from_frame(latest)
    return out, missing


def top_from_snapshot_row(row: Mapping[str, Any]) -> TopBook | None:
    """Top of one stored candidate row. ``None`` when it holds no book prices."""
    received = row.get("book_received_at")
    if received is None:
        return None
    best_bid = row.get("best_bid")
    best_ask = row.get("best_ask")
    payload = row.get("payload") or {}
    book_block = payload.get("book") if isinstance(payload, Mapping) else None
    exchange = None
    if isinstance(book_block, Mapping) and book_block.get("exchange_time"):
        exchange = datetime.fromisoformat(str(book_block["exchange_time"]))
    return TopBook(
        source=c.SOURCE_SNAPSHOT,
        observed_at=received,
        best_bid=None if best_bid is None else Decimal(str(best_bid)),
        best_ask=None if best_ask is None else Decimal(str(best_ask)),
        exchange_time=exchange,
    )
