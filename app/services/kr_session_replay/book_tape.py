"""Read NXT books from the fillwire KIS book tape (hk 7639).

Since 2026-12-01 the fillwire KIS book tape records NXT books (KIS TR
``H0NXASP0``, venue ``NXT``) for NXT-eligible targets in 08:00-08:50 and
15:40-20:00 KST. Each line of ``<root>/<UTC date>/kr.jsonl`` (older days
``kr.jsonl.gz``) is one JSON object:

* ``{"kind": "book", "received_at": "...Z", "market": "kr", "venue": "NXT",
  "tr": "H0NXASP0", "symbol": "000660", "provider_time": {"hour": "HHMMSS"},
  "raw": "0|H0NXASP0|001|<^-separated fields>"}``
* ``{"kind": "resync", "received_at": "...Z", "reason": "reconnect", ...}`` —
  a gap marker: no book is known between the last book before it and the next
  book after it.

Field positions of ``raw`` follow the official KIS sample for H0NXASP0
(open-trading-api f098dc73, ``examples_llm/domestic_stock/asking_price_nxt``):
65 columns per record — 0 ``MKSC_SHRN_ISCD``, 1 ``BSOP_HOUR``,
2 ``HOUR_CLS_CODE``, 3-12 ``ASKP1..10``, 13-22 ``BIDP1..10``,
23-32 ``ASKP_RSQN1..10``, 33-42 ``BIDP_RSQN1..10``, then totals and expected
execution fields this reader does not use. The live feed sends 62 columns
per record with the same first 45 (``LIVE_FIELDS_PER_RECORD``); a frame whose
field count is not ``count x 65`` or ``count x 62`` is rejected, never
re-aligned. Until fillwire hk 7646 the recorder wrote live NXT frames as
``{"kind": "frame_error", "venue": "NXT", "tr": "H0NXASP0", "raw": ...}``;
those rows are read as books too.

A KST session spans two UTC date folders (08:00 KST is 23:00 UTC of the day
before), so both are read and rows are kept by the KST date of ``received_at``.

The parser is pure; :func:`read_book_tape` only opens files for reading.
Books are returned with venue ``NTX`` (the stored NXT minute label the
evaluator filters on).
"""

from __future__ import annotations

import gzip
import json
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from app.services.kr_session_replay.model import NTX, BookLevel, Quote, QuoteTape
from app.services.kr_session_replay.segments import KST

NXT_TR = "H0NXASP0"
NXT_VENUE = "NXT"
#: Columns per record in the official H0NXASP0 sample.
FIELDS_PER_RECORD = 65
#: Columns per record of the live H0NXASP0 feed (observed 2026-12-01 in the
#: tape's ``frame_error`` rows; fillwire hk 7646). Its first 45 columns match
#: the sample: symbol, hour, hour class, 10 ask prices, 10 bid prices, 10 ask
#: sizes, 10 bid sizes, total ask, total bid; the trailing columns are not read.
LIVE_FIELDS_PER_RECORD = 62
RECORD_WIDTHS = (FIELDS_PER_RECORD, LIVE_FIELDS_PER_RECORD)
LEVELS = 10
_ASK_PRICE = 3
_BID_PRICE = _ASK_PRICE + LEVELS
_ASK_SIZE = _BID_PRICE + LEVELS
_BID_SIZE = _ASK_SIZE + LEVELS

#: Closed reasons a line is not used.
REJECT_REASONS = (
    "not_json",
    "not_an_object",
    "unknown_kind",
    "bad_received_at",
    "not_kr_market",
    "tr_mismatch",
    "venue_unproven",
    "raw_malformed",
    "encrypted_frame",
    "field_count",
    "symbol_mismatch",
    "bad_number",
)


class RowRejected(ValueError):
    def __init__(self, reason: str) -> None:
        assert reason in REJECT_REASONS, reason
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class BookRow:
    """One NXT book record from the tape."""

    symbol: str
    quote: Quote
    hour_class: str
    session: str | None


@dataclass(frozen=True, slots=True)
class ResyncRow:
    received_at: datetime
    symbol: str | None
    reason: str | None


@dataclass(frozen=True, slots=True)
class OtherRow:
    """A row that is not an NXT book (e.g. a KRX book): coverage only."""

    received_at: datetime


ParsedRow = BookRow | ResyncRow | OtherRow


def _received_at(value: Any) -> datetime:
    if not isinstance(value, str):
        raise RowRejected("bad_received_at")
    try:
        moment = datetime.fromisoformat(value)
    except ValueError as exc:
        raise RowRejected("bad_received_at") from exc
    if moment.tzinfo is None:
        raise RowRejected("bad_received_at")
    return moment


def _number(text: str) -> Decimal:
    text = text.strip()
    if not text.isdigit():
        raise RowRejected("bad_number")
    try:
        return Decimal(text)
    except InvalidOperation as exc:  # pragma: no cover - isdigit guards this
        raise RowRejected("bad_number") from exc


def _levels(prices: Sequence[str], sizes: Sequence[str]) -> tuple[BookLevel, ...]:
    out: list[BookLevel] = []
    for price_text, size_text in zip(prices, sizes, strict=True):
        price = _number(price_text)
        size = _number(size_text)
        if price <= 0:
            continue  # empty level
        out.append(BookLevel(price=price, quantity=size))
    return tuple(out)


def parse_nxt_records(raw: str) -> list[tuple[str, str, str, tuple, tuple]]:
    """Split an H0NXASP0 frame into ``(symbol, hour, hour_class, bids, asks)``."""
    parts = raw.split("|", 3)
    if len(parts) != 4:
        raise RowRejected("raw_malformed")
    flag, tr, count_text, payload = parts
    if flag != "0":
        raise RowRejected("encrypted_frame")
    if tr != NXT_TR:
        raise RowRejected("tr_mismatch")
    if not count_text.isdigit() or int(count_text) < 1:
        raise RowRejected("raw_malformed")
    count = int(count_text)
    fields = payload.split("^")
    width = next((w for w in RECORD_WIDTHS if len(fields) == count * w), None)
    if width is None:
        raise RowRejected("field_count")
    records = []
    for start in range(0, len(fields), width):
        rec = fields[start : start + width]
        asks = _levels(
            rec[_ASK_PRICE : _ASK_PRICE + LEVELS], rec[_ASK_SIZE : _ASK_SIZE + LEVELS]
        )
        bids = _levels(
            rec[_BID_PRICE : _BID_PRICE + LEVELS], rec[_BID_SIZE : _BID_SIZE + LEVELS]
        )
        records.append((rec[0].strip(), rec[1].strip(), rec[2].strip(), bids, asks))
    return records


def _raw_tr(obj: dict[str, Any]) -> str | None:
    raw = obj.get("raw")
    if not isinstance(raw, str):
        return None
    header = raw.split("|", 2)
    return header[1] if len(header) >= 2 else None


def _establishes_non_nxt(obj: dict[str, Any]) -> bool:
    """A conflicting NXT identifier prevents treating the line as coverage."""
    if obj.get("venue") == NXT_VENUE or NXT_TR in (obj.get("tr"), _raw_tr(obj)):
        return False
    return (
        obj.get("venue") == "KRX"
        or "H0STASP0" in (obj.get("tr"), _raw_tr(obj))
        or obj.get("kind") in ("trade", "resync")
    )


def parse_line(line: str) -> list[ParsedRow]:
    """Parse one tape line. Raises :class:`RowRejected` for an unusable line.

    An NXT book line may carry several records (``count`` > 1); one row is
    returned per record. A ``frame_error`` row (the recorder could not parse
    the frame, e.g. the live 62-column layout before fillwire hk 7646) is read
    the same way when its ``raw`` is a complete H0NXASP0 frame. A record whose
    prices are all zero (before the open) is not a book. Any other line is
    returned as coverage only if its identifiers establish it as non-NXT.
    """
    try:
        obj = json.loads(line)
    except ValueError as exc:
        raise RowRejected("not_json") from exc
    if not isinstance(obj, dict):
        raise RowRejected("not_an_object")
    kind = obj.get("kind")
    if kind not in ("book", "resync", "frame_error"):
        raise RowRejected("unknown_kind")
    received = _received_at(obj.get("received_at"))
    market = obj.get("market")
    if market is not None and market != "kr":
        raise RowRejected("not_kr_market")
    if kind == "resync":
        if _raw_tr(obj) == NXT_TR:
            raise RowRejected("unknown_kind")
        symbol = obj.get("symbol")
        return [
            ResyncRow(
                received_at=received,
                symbol=symbol if isinstance(symbol, str) and symbol else None,
                reason=obj.get("reason")
                if isinstance(obj.get("reason"), str)
                else None,
            )
        ]
    if obj.get("venue") != NXT_VENUE:
        if _establishes_non_nxt(obj):
            return [OtherRow(received_at=received)]
        raise RowRejected("venue_unproven")
    if obj.get("tr") != NXT_TR:
        raise RowRejected("tr_mismatch")
    raw = obj.get("raw")
    if not isinstance(raw, str):
        raise RowRejected("raw_malformed")
    records = parse_nxt_records(raw)
    symbol = obj.get("symbol")
    if (kind == "book" or symbol is not None) and symbol not in {
        record[0] for record in records
    }:
        raise RowRejected("symbol_mismatch")
    records = [record for record in records if record[3] or record[4]]
    if not records:
        return [OtherRow(received_at=received)]
    session = obj.get("session") if isinstance(obj.get("session"), str) else None
    return [
        BookRow(
            symbol=symbol,
            quote=Quote(
                received_at=received,
                venue=NTX,
                bids=bids,
                asks=asks,
                provider_time=hour,
            ),
            hour_class=hour_class,
            session=session,
        )
        for symbol, hour, hour_class, bids, asks in records
    ]


@dataclass(slots=True)
class _Accumulator:
    symbols: frozenset[str]
    books: dict[str, list[Quote]] = field(default_factory=dict)
    resyncs: list[ResyncRow] = field(default_factory=list)
    rejected_books: list[datetime] = field(default_factory=list)
    rejected: dict[str, int] = field(default_factory=dict)
    rows_read: int = 0
    rows_in_day: int = 0
    first: datetime | None = None
    last: datetime | None = None
    hour_classes: dict[str, int] = field(default_factory=dict)
    sessions: dict[str, int] = field(default_factory=dict)

    def note(self, moment: datetime) -> None:
        self.rows_in_day += 1
        self.first = moment if self.first is None else min(self.first, moment)
        self.last = moment if self.last is None else max(self.last, moment)


def _received_of(row: ParsedRow) -> datetime:
    return row.quote.received_at if isinstance(row, BookRow) else row.received_at


def _rejected_book_at(
    line: str, fallback: datetime
) -> tuple[datetime | None, datetime | None]:
    """Trust only the envelope for receipt and positive exclusion of non-NXT data."""
    try:
        obj = json.loads(line)
    except ValueError:
        return fallback, None
    if not isinstance(obj, dict):
        return fallback, None
    try:
        received = _received_at(obj.get("received_at"))
    except RowRejected:
        received = None
    if _establishes_non_nxt(obj):
        return None, received
    return received or fallback, received


def collect_rows(
    lines: Iterable[str], day: date, symbols: Sequence[str]
) -> _Accumulator:
    acc = _Accumulator(symbols=frozenset(symbols))
    acc.books = {symbol: [] for symbol in symbols}
    day_start = datetime(day.year, day.month, day.day, tzinfo=KST)
    previous = None
    for line in lines:
        if not line.strip():
            continue
        acc.rows_read += 1
        try:
            rows = parse_line(line)
        except RowRejected as exc:
            acc.rejected[exc.reason] = acc.rejected.get(exc.reason, 0) + 1
            # Preserve file order when a readable book was the last line:
            # the rejected line cannot invalidate that book at its own receipt.
            fallback = previous + timedelta(microseconds=1) if previous else day_start
            marker, received = _rejected_book_at(line, fallback)
            if marker is not None and marker.astimezone(KST).date() == day:
                acc.rejected_books.append(marker)
            previous = received or previous
            continue
        previous = _received_of(rows[0])
        if previous.astimezone(KST).date() != day:
            continue
        acc.note(previous)
        for row in rows:
            if isinstance(row, ResyncRow):
                acc.resyncs.append(row)
            elif isinstance(row, BookRow) and row.symbol in acc.symbols:
                acc.books[row.symbol].append(row.quote)
                acc.hour_classes[row.hour_class] = (
                    acc.hour_classes.get(row.hour_class, 0) + 1
                )
                if row.session is not None:
                    acc.sessions[row.session] = acc.sessions.get(row.session, 0) + 1
    return acc


def tapes_from_rows(
    acc: _Accumulator, symbols: Sequence[str], files: Sequence[str]
) -> dict[str, QuoteTape]:
    """One :class:`QuoteTape` per symbol from collected rows."""
    common = {
        "source": "fillwire kis_book_tape (H0NXASP0, venue NXT)",
        "files": list(files),
        "rows_read": acc.rows_read,
        "rows_in_day": acc.rows_in_day,
        "rejected": dict(sorted(acc.rejected.items())),
        "covered_from": acc.first.astimezone(KST).isoformat() if acc.first else None,
        "covered_until": acc.last.astimezone(KST).isoformat() if acc.last else None,
        "sessions": dict(sorted(acc.sessions.items())),
        "hour_class_codes": dict(sorted(acc.hour_classes.items())),
    }
    if not files:
        return {
            symbol: QuoteTape(
                status="none",
                reason="no_book_tape_file",
                evidence={**common, "nxt_books": 0},
            )
            for symbol in symbols
        }
    out: dict[str, QuoteTape] = {}
    rejected_books = tuple(sorted(set(acc.rejected_books)))
    for symbol in symbols:
        quotes = tuple(sorted(acc.books.get(symbol, ()), key=lambda q: q.received_at))
        resyncs = tuple(
            sorted(
                row.received_at
                for row in acc.resyncs
                if row.symbol is None or row.symbol == symbol
            )
        )
        out[symbol] = QuoteTape(
            status="available",
            reason=None,
            quotes=quotes,
            evidence={**common, "nxt_books": len(quotes), "resyncs": len(resyncs)},
            resyncs=resyncs,
            covered_until=acc.last,
            rejected_books=rejected_books,
        )
    return out


def tape_files(root: Path, day: date) -> list[Path]:
    """The ``kr`` tape files that can hold rows of the KST ``day``.

    One file per UTC date folder: ``kr.jsonl`` when present (the live or not
    yet compressed file), else ``kr.jsonl.gz``.
    """
    out: list[Path] = []
    for utc_day in (day - timedelta(days=1), day):
        folder = root / utc_day.isoformat()
        plain, packed = folder / "kr.jsonl", folder / "kr.jsonl.gz"
        if plain.is_file():
            out.append(plain)
        elif packed.is_file():
            out.append(packed)
    return out


def _lines(paths: Sequence[Path]) -> Iterator[str]:
    for path in paths:
        opener = gzip.open if path.suffix == ".gz" else open
        with opener(path, "rt", encoding="utf-8") as handle:  # type: ignore[operator]
            yield from handle


def read_book_tape(
    root: Path, day: date, symbols: Sequence[str]
) -> dict[str, QuoteTape]:
    """Read the NXT books of ``symbols`` for the KST ``day`` (read-only)."""
    files = tape_files(root, day)
    acc = collect_rows(_lines(files), day, symbols)
    return tapes_from_rows(acc, symbols, [str(path) for path in files])


__all__ = [
    "FIELDS_PER_RECORD",
    "LIVE_FIELDS_PER_RECORD",
    "RECORD_WIDTHS",
    "NXT_TR",
    "REJECT_REASONS",
    "BookRow",
    "OtherRow",
    "ResyncRow",
    "RowRejected",
    "collect_rows",
    "parse_line",
    "parse_nxt_records",
    "read_book_tape",
    "tape_files",
    "tapes_from_rows",
]
