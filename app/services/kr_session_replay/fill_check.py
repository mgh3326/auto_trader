"""Judge an NXT limit order against recorded NXT books (hk 7639). Pure.

A recorded book is in effect from its receipt until the next book of the same
symbol. The book in effect when the order goes live is the last book received
at or before that moment within the session (``standing``); later books are
checked in receipt order. A book is never known:

* before the first book when no standing book exists (``no_book_at_window_start``),
* between the last book before and the first book after a reconnect marker
  (``resync_gap_in_window``),
* after the tape's last row of any kind, beyond a short tolerance
  (``tape_ends_before_window_end``).

A buy limit fills only on a book whose best ask is at or below the limit and
whose ask sizes at prices at or below the limit add up to the order quantity
(a sell limit symmetrically on bids at or above the limit). The check has
three closed outcomes:

* ``fillable`` — such a book was in effect while the order was live; the book
  time is recorded.
* ``not_fillable`` — books cover the whole validity window with no gap, and
  none was sufficient; the closest book is recorded.
* ``undeterminable`` — no NXT book for the symbol in the window, any unknown
  interval in it, or the session not yet closed. Never reported as unfilled.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any

from pandas import Timestamp

from app.services.kr_session_replay.book_tape import (
    LIVE_FIELDS_PER_RECORD,
    NXT_TR,
)
from app.services.kr_session_replay.model import NTX, BookLevel, Quote, QuoteTape
from app.services.kr_session_replay.segments import KST, dec, iso_kst

FILLABLE = "fillable"
NOT_FILLABLE = "not_fillable"
UNDETERMINABLE = "undeterminable"
STATUSES = (FILLABLE, NOT_FILLABLE, UNDETERMINABLE)

#: The tape is taken to cover the window when its last row is at most this
#: long before the window end (books stop arriving at the 20:00 close).
TAPE_END_TOLERANCE = timedelta(seconds=60)


@dataclass(frozen=True, slots=True)
class Fill:
    at: datetime
    price: Decimal  # volume-weighted over the levels taken
    quantity: Decimal
    levels: tuple[BookLevel, ...]


@dataclass(frozen=True, slots=True)
class Unknown:
    start: datetime
    end: datetime | None  # None = open-ended
    reason: str


@dataclass(frozen=True, slots=True)
class Event:
    """A book in effect from ``at`` (its receipt, or the order start)."""

    at: datetime
    quote: Quote


@dataclass(frozen=True, slots=True)
class Timeline:
    events: tuple[Event, ...]
    unknown: tuple[Unknown, ...]

    def first_unknown(self, start: datetime, end: datetime) -> Unknown | None:
        """The earliest unknown interval overlapping ``[start, end)``."""
        hits = [
            gap
            for gap in self.unknown
            if gap.start < end and (gap.end is None or gap.end > start)
        ]
        return min(hits, key=lambda gap: gap.start) if hits else None


@dataclass(frozen=True, slots=True)
class FillCheck:
    status: str
    reason: str | None
    fill: Fill | None = None
    #: Receipt time of the book the fill used (``fill.at`` is when the order
    #: met it: the receipt, or the order start for the standing book).
    book_received_at: datetime | None = None
    closest: Quote | None = None
    closest_size_within_limit: Decimal | None = None
    #: An unknown interval precedes the fill: the order may have filled
    #: earlier, so ``fill.at`` is only the latest possible fill time.
    unobserved_before_fill: bool = False

    def to_json(self, side: str) -> dict[str, Any]:
        closest = None
        if self.closest is not None:
            levels = _opposite(self.closest, side)
            closest = {
                "received_at": iso_kst(self.closest.received_at),
                "provider_time": self.closest.provider_time,
                "best_price": dec(levels[0].price) if levels else None,
                "size_within_limit": dec(self.closest_size_within_limit),
            }
        return {
            "check": self.status,
            "reason": self.reason,
            "book_time": iso_kst(self.fill.at) if self.fill else None,
            "book_received_at": iso_kst(self.book_received_at),
            "unobserved_before_fill": self.unobserved_before_fill,
            "closest_book": closest,
        }


@dataclass(frozen=True, slots=True)
class ComparisonLine:
    untimed_gap: bool = False
    quotes: tuple[Quote, ...] = ()
    rejected_at: datetime | None = None
    resync_at: datetime | None = None


def _recorder_book_number(value: str) -> bool:
    """Recorder price and quantity fields are nonnegative int64s or empty."""
    if not value:
        return True
    if not value.isascii() or not value.isdecimal():
        return False
    significant = value.lstrip("0")
    limit = "9223372036854775807"
    return len(significant) < len(limit) or (
        len(significant) == len(limit) and significant <= limit
    )


def _valid_raw_book_hour(hour: str) -> bool:
    return (
        len(hour) == 6
        and hour.isascii()
        and hour.isdecimal()
        and hour[:2] <= "23"
        and hour[2:4] <= "59"
        and hour[4:] <= "59"
    )


def _valid_record(fields: list[str]) -> bool:
    return (
        len(fields) >= 45
        and re.fullmatch(r"[A-Za-z0-9]{6}", fields[0]) is not None
        and _valid_raw_book_hour(fields[1])
        and all(_recorder_book_number(value) for value in fields[3:45])
    )


def _proven_records(
    header: list[str], received: Timestamp
) -> tuple[int, list[list[str]]]:
    if (
        len(header) != 4
        or header[:2] != ["0", NXT_TR]
        or re.fullmatch(r"[0-9]{1,3}", header[2]) is None
        or int(header[2]) == 0
    ):
        return 0, []
    count = int(header[2])
    fields = header[3].split("^")
    width, remainder = divmod(len(fields), count)
    if remainder or width not in (LIVE_FIELDS_PER_RECORD, 65):
        return 0, []
    records = [fields[i : i + width] for i in range(0, len(fields), width)]
    if not all(_valid_record(record) for record in records):
        return 0, []
    if width == LIVE_FIELDS_PER_RECORD and count > 1:
        receipt_kst = received.tz_convert(KST)

        def current_hour(record: list[str]) -> bool:
            hour = record[1]
            exchange_time = receipt_kst.replace(
                hour=int(hour[:2]),
                minute=int(hour[2:4]),
                second=int(hour[4:]),
                microsecond=0,
                nanosecond=0,
            )
            return abs(receipt_kst - exchange_time) <= timedelta(seconds=60)

        # Tail loss can make a 65-column batch look 62 columns wide while
        # leaving the second 65-column record's required fields intact.
        alternate = fields[65:110]
        if not all(current_hour(record) for record in records) or (
            _valid_record(alternate) and current_hour(alternate)
        ):
            return 0, []
    return width, records


def _proven_levels(record: list[str], prices: int, sizes: int) -> tuple[BookLevel, ...]:
    return tuple(
        BookLevel(price=price, quantity=Decimal(size.lstrip("0") or "0"))
        for price_text, size in zip(
            record[prices : prices + 10], record[sizes : sizes + 10], strict=True
        )
        if (price := Decimal(price_text.lstrip("0") or "0")) > 0
    )


def comparison_book_line(line: str, day: date, symbol: str) -> ComparisonLine:
    """Return only target books and gaps, using the full receipt timestamp."""
    try:
        row = json.loads(line)
    except ValueError:
        return ComparisonLine(untimed_gap=True)
    if not isinstance(row, dict):
        return ComparisonLine(untimed_gap=True)
    kind, venue, tr = row.get("kind"), row.get("venue"), row.get("tr")
    raw = row.get("raw")
    header = raw.split("|", 3) if isinstance(raw, str) else []
    raw_tr = header[1] if len(header) >= 2 else None
    nxt = venue == "NXT" or NXT_TR in (tr, raw_tr)
    krx_trs = ("H0STASP0", "H0STCNT0")
    krx = not nxt and (venue == "KRX" or tr in krx_trs or raw_tr in krx_trs)
    reconnect = kind == "resync" or row.get("reason") == "reconnect"
    if not reconnect and (krx or (not nxt and kind not in ("book", "frame_error"))):
        return ComparisonLine()

    try:
        received_text = row["received_at"]
        received = Timestamp(received_text) if isinstance(received_text, str) else None
    except (KeyError, ValueError, TypeError, OverflowError):
        received = None
    if received is None or received.tzinfo is None:
        return ComparisonLine(untimed_gap=True)
    if received.astimezone(KST).date() != day:
        return ComparisonLine()
    if reconnect:
        owner = row.get("symbol")
        clean_scope = (
            kind == "resync"
            and not nxt
            and not krx
            and row.get("market") in (None, "kr")
            and isinstance(owner, str)
            and len(owner) == 6
            and owner.isascii()
            and owner.isalnum()
        )
        return ComparisonLine(
            resync_at=None if clean_scope and owner != symbol else received
        )

    width, records = _proven_records(header, received)
    owners = {record[0] for record in records}
    envelope_symbol = row.get("symbol")
    symbol_matches = isinstance(envelope_symbol, str) and envelope_symbol in owners
    legacy = (
        kind == "frame_error"
        and envelope_symbol is None
        and width == LIVE_FIELDS_PER_RECORD
        and row.get("reason")
        == "book: malformed frame: NXT book has 62 fields per record, want 65"
    )
    if (
        not records
        or (venue, tr) != ("NXT", NXT_TR)
        or row.get("market") not in (None, "kr")
        or not (legacy or (kind == "book" and symbol_matches))
    ):
        if symbol_matches and symbol not in owners:
            return ComparisonLine()
        return ComparisonLine(rejected_at=received)
    return ComparisonLine(
        quotes=tuple(
            Quote(
                received_at=received,
                venue=NTX,
                bids=_proven_levels(record, 13, 33),
                asks=_proven_levels(record, 3, 23),
                provider_time=record[1],
            )
            for record in records
            if record[0] == symbol
        )
    )


def nxt_books(tape: QuoteTape) -> list[Quote]:
    return sorted(
        (quote for quote in tape.quotes if quote.venue == NTX),
        key=lambda quote: quote.received_at,
    )


def book_at(tape: QuoteTape, moment: datetime, day: date) -> Quote | None:
    """The last NXT book received at or before ``moment`` on the KST ``day``.

    Books received after ``moment`` are never returned: this is what was
    visible at that time.
    """
    return next(
        (
            quote
            for quote in reversed(nxt_books(tape))
            if quote.received_at <= moment
            and quote.received_at.astimezone(KST).date() == day
        ),
        None,
    )


def book_json(quote: Quote | None) -> dict[str, Any] | None:
    """Top of book and every displayed level of one recorded book."""
    if quote is None:
        return None

    def levels(side: Sequence[BookLevel]) -> list[dict[str, str | None]]:
        return [
            {"price": dec(level.price), "quantity": dec(level.quantity)}
            for level in side
        ]

    return {
        "received_at": iso_kst(quote.received_at),
        "provider_time": quote.provider_time,
        "best_bid": dec(quote.bids[0].price) if quote.bids else None,
        "best_bid_size": dec(quote.bids[0].quantity) if quote.bids else None,
        "best_ask": dec(quote.asks[0].price) if quote.asks else None,
        "best_ask_size": dec(quote.asks[0].quantity) if quote.asks else None,
        "bids": levels(quote.bids),
        "asks": levels(quote.asks),
    }


def _resync_gaps(books: Sequence[Quote], resyncs: Sequence[datetime]) -> list[Unknown]:
    gaps: list[Unknown] = []
    floor = datetime.min.replace(tzinfo=books[0].received_at.tzinfo) if books else None
    for marker in resyncs:
        before = [quote.received_at for quote in books if quote.received_at <= marker]
        after = [quote.received_at for quote in books if quote.received_at > marker]
        start = before[-1] if before else (floor or marker)
        gaps.append(
            Unknown(
                start=start,
                end=after[0] if after else None,
                reason="resync_gap_in_window",
            )
        )
    return gaps


def timeline(
    tape: QuoteTape, *, after: datetime, before: datetime, standing_from: datetime
) -> Timeline:
    """Books in effect over ``[after, before)`` and the intervals not known."""
    books = nxt_books(tape)
    unknown = _resync_gaps(books, tape.resyncs)
    coverage_end = (
        tape.covered_until + TAPE_END_TOLERANCE
        if tape.covered_until is not None
        else (books[-1].received_at if books else after)
    )
    unknown.append(
        Unknown(start=coverage_end, end=None, reason="tape_ends_before_window_end")
    )

    events: list[Event] = []
    standing = next(
        (
            quote
            for quote in reversed(books)
            if standing_from <= quote.received_at <= after
        ),
        None,
    )
    if standing is not None and not any(
        gap.start < after and (gap.end is None or gap.end > standing.received_at)
        for gap in unknown
    ):
        events.append(Event(at=after, quote=standing))
    later = [quote for quote in books if after < quote.received_at < before]
    if not events:
        first = later[0].received_at if later else None
        unknown.append(
            Unknown(start=after, end=first, reason="no_book_at_window_start")
        )
    events.extend(Event(at=quote.received_at, quote=quote) for quote in later)
    return Timeline(events=tuple(events), unknown=tuple(unknown))


def _within(side: str, limit: Decimal):
    if side == "buy":
        return lambda price: price <= limit
    return lambda price: price >= limit


def _opposite(quote: Quote, side: str) -> tuple[BookLevel, ...]:
    levels = quote.asks if side == "buy" else quote.bids
    return tuple(
        sorted(
            (level for level in levels if level.quantity > 0),
            key=lambda level: level.price,
            reverse=side == "sell",
        )
    )


def take(
    levels: Sequence[BookLevel], wanted: Decimal, acceptable
) -> tuple[Decimal, Decimal, tuple[BookLevel, ...]]:
    """Walk levels best first while acceptable; return (qty, notional, taken)."""
    remaining = wanted
    notional = Decimal(0)
    taken: list[BookLevel] = []
    for level in levels:
        if remaining <= 0 or not acceptable(level.price):
            break
        size = min(remaining, level.quantity)
        taken.append(BookLevel(price=level.price, quantity=size))
        notional += size * level.price
        remaining -= size
    return wanted - remaining, notional, tuple(taken)


def make_fill(at: datetime, quantity: Decimal, notional: Decimal, taken) -> Fill:
    return Fill(at=at, price=notional / quantity, quantity=quantity, levels=taken)


def limit_check(
    tape: QuoteTape,
    *,
    side: str,
    limit: Decimal,
    quantity: Decimal,
    after: datetime,
    before: datetime,
    standing_from: datetime,
    session_complete: bool,
) -> FillCheck:
    """Fill check of a limit order live over ``[after, before)``."""
    if side not in ("buy", "sell"):
        raise ValueError(side)
    if tape.status != "available":
        return FillCheck(UNDETERMINABLE, tape.reason or "no_book_tape")
    line = timeline(tape, after=after, before=before, standing_from=standing_from)
    if not line.events:
        return FillCheck(UNDETERMINABLE, "no_nxt_book_in_window")
    acceptable = _within(side, limit)
    closest: Quote | None = None
    closest_key: tuple | None = None
    closest_size = Decimal(0)
    for event in line.events:
        levels = _opposite(event.quote, side)
        if not levels:
            continue
        size = sum(
            (level.quantity for level in levels if acceptable(level.price)), Decimal(0)
        )
        if size >= quantity:
            filled, notional, taken = take(levels, quantity, acceptable)
            gap = line.first_unknown(after, event.at)
            return FillCheck(
                FILLABLE,
                None,
                fill=make_fill(event.at, filled, notional, taken),
                unobserved_before_fill=gap is not None,
                book_received_at=event.quote.received_at,
            )
        best = levels[0].price
        # Closest: the most size within the limit, else the best price nearest it.
        shortfall = (best - limit) if side == "buy" else (limit - best)
        key = (0, -size) if size > 0 else (1, shortfall)
        if closest_key is None or key < closest_key:
            closest, closest_key, closest_size = event.quote, key, size
    if not session_complete:
        return FillCheck(UNDETERMINABLE, "session_not_closed")
    gap = line.first_unknown(after, before)
    if gap is not None:
        return FillCheck(UNDETERMINABLE, gap.reason)
    if closest is None:
        return FillCheck(NOT_FILLABLE, "no_opposite_side_displayed")
    reason = (
        "size_short_within_limit" if closest_size > 0 else "price_never_within_limit"
    )
    return FillCheck(
        NOT_FILLABLE,
        reason,
        closest=closest,
        closest_size_within_limit=closest_size,
    )


__all__ = [
    "FILLABLE",
    "NOT_FILLABLE",
    "STATUSES",
    "TAPE_END_TOLERANCE",
    "UNDETERMINABLE",
    "Event",
    "Fill",
    "FillCheck",
    "Timeline",
    "Unknown",
    "book_at",
    "book_json",
    "limit_check",
    "make_fill",
    "nxt_books",
    "take",
    "timeline",
]
