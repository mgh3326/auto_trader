"""Reader for the fillwire Upbit public recorder files (hk 6024). Pinned.

The recorder (fillwire ``internal/upbit``, service ``fillwire-upbit`` on the
pi) appends one JSON record per line to
``<root>/upbit/<UTC date>/<market>.jsonl`` and gzips the file when the UTC day
closes (``.jsonl.gz``). A record is ``{"kind", "market", "received_at",
"raw"?, "reason"?}``; ``kind`` is ``orderbook``, ``trade``, ``gap``,
``connected`` or ``heartbeat``. This module only reads files: no network, no
database, nothing written.

Decoding mirrors fillwire ``internal/exec/upbit/record.go``: a line that is not
a record is an error; a frame inside a record that cannot be used is a
``refused`` event (counted, never priced). Differences, stated:

* prices are exact decimals, not whole won, so ``KRW-USDT`` can be read;
* only the touch is validated eagerly; the deeper levels are parsed and
  validated when an order needs them (``Book.depth``), and a frame whose depth
  is invalid is then refused for that use.
"""

from __future__ import annotations

import gzip
import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path

NS = 1_000_000_000


class RecordError(ValueError):
    """A line that is not a recorder record."""


def parse_time_ns(text: str) -> int:
    """RFC 3339 with up to nanosecond fraction to integer UTC nanoseconds."""
    if not isinstance(text, str) or len(text) < 20 or text[10] != "T":
        raise RecordError(f"bad time {text!r}")
    head, rest = text[:19], text[19:]
    from datetime import datetime

    try:
        base = datetime.strptime(head, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=UTC)
    except ValueError as exc:
        raise RecordError(f"bad time {text!r}") from exc
    frac_ns = 0
    if rest.startswith("."):
        i = 1
        while i < len(rest) and rest[i].isdigit():
            i += 1
        digits = rest[1:i]
        if not digits or len(digits) > 9:
            raise RecordError(f"bad time fraction {text!r}")
        frac_ns = int(digits.ljust(9, "0"))
        rest = rest[i:]
    if rest == "Z":
        offset_s = 0
    elif len(rest) == 6 and rest[0] in "+-" and rest[3] == ":":
        sign = 1 if rest[0] == "+" else -1
        try:
            offset_s = sign * (int(rest[1:3]) * 3600 + int(rest[4:6]) * 60)
        except ValueError as exc:
            raise RecordError(f"bad time offset {text!r}") from exc
    else:
        raise RecordError(f"bad time zone {text!r}")
    return (int(base.timestamp()) - offset_s) * NS + frac_ns


def format_ns(ns: int) -> str:
    from datetime import datetime

    sec, frac = divmod(ns, NS)
    stamp = datetime.fromtimestamp(sec, tz=UTC).strftime("%Y-%m-%dT%H:%M:%S")
    return f"{stamp}.{frac:09d}Z" if frac else f"{stamp}Z"


def _dec(value: object) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


@dataclass(frozen=True)
class Level:
    price: Decimal
    qty: Decimal


@dataclass
class Book:
    """One orderbook frame: a full snapshot of the subscribed depth."""

    at: int
    bid: Decimal
    ask: Decimal
    units: list = field(repr=False)
    _depth: tuple[tuple[Level, ...], tuple[Level, ...]] | None = field(
        default=None, repr=False
    )
    _depth_ok: bool | None = field(default=None, repr=False)

    @property
    def mid(self) -> Decimal:
        return (self.bid + self.ask) / 2

    def depth(self) -> tuple[tuple[Level, ...], tuple[Level, ...]] | None:
        """``(asks ascending, bids descending)``, or None if a level is
        empty, unreadable or out of price order."""
        if self._depth_ok is None:
            asks: list[Level] = []
            bids: list[Level] = []
            ok = True
            for i, u in enumerate(self.units):
                if not isinstance(u, dict):
                    ok = False
                    break
                ap, bp = _dec(u.get("ask_price")), _dec(u.get("bid_price"))
                aq, bq = _dec(u.get("ask_size")), _dec(u.get("bid_size"))
                if None in (ap, bp, aq, bq) or ap <= 0 or bp <= 0 or aq <= 0 or bq <= 0:  # type: ignore[operator]
                    ok = False
                    break
                if i > 0 and (ap <= asks[-1].price or bp >= bids[-1].price):  # type: ignore[operator]
                    ok = False
                    break
                asks.append(Level(ap, aq))  # type: ignore[arg-type]
                bids.append(Level(bp, bq))  # type: ignore[arg-type]
            self._depth_ok = ok
            self._depth = (tuple(asks), tuple(bids)) if ok else None
        return self._depth


@dataclass(frozen=True)
class Trade:
    at: int
    price: Decimal
    qty: Decimal
    #: ``ASK`` = seller-initiated (hit the bids), ``BID`` = buyer-initiated.
    aggressor: str
    seq: int
    snapshot: bool


@dataclass(frozen=True)
class Event:
    kind: str  # book, trade, gap, connected, refused, other
    market: str
    at: int
    book: Book | None = None
    trade: Trade | None = None
    reason: str = ""


def _book(raw: object, market: str, at: int) -> Book | None:
    if (
        not isinstance(raw, dict)
        or raw.get("type") != "orderbook"
        or raw.get("code") != market
    ):
        return None
    ts = raw.get("timestamp")
    if not isinstance(ts, int) or isinstance(ts, bool) or ts <= 0:
        return None
    units = raw.get("orderbook_units")
    if not isinstance(units, list) or not units or not isinstance(units[0], dict):
        return None
    u = units[0]
    ask, bid = _dec(u.get("ask_price")), _dec(u.get("bid_price"))
    aq, bq = _dec(u.get("ask_size")), _dec(u.get("bid_size"))
    if None in (ask, bid, aq, bq):
        return None
    if ask <= 0 or bid <= 0 or aq <= 0 or bq <= 0 or bid >= ask:  # type: ignore[operator]
        return None
    return Book(at=at, bid=bid, ask=ask, units=units)  # type: ignore[arg-type]


def _trade(raw: object, market: str, at: int) -> Trade | None:
    if (
        not isinstance(raw, dict)
        or raw.get("type") != "trade"
        or raw.get("code") != market
    ):
        return None
    ts = raw.get("timestamp")
    if not isinstance(ts, int) or isinstance(ts, bool) or ts <= 0:
        return None
    price, qty = _dec(raw.get("trade_price")), _dec(raw.get("trade_volume"))
    if price is None or qty is None or price <= 0 or qty <= 0:
        return None
    side = raw.get("ask_bid")
    if side not in ("ASK", "BID"):
        return None
    seq = raw.get("sequential_id")
    seq = seq if isinstance(seq, int) and not isinstance(seq, bool) else 0
    return Trade(
        at=at,
        price=price,
        qty=qty,
        aggressor=side,
        seq=seq,
        snapshot=raw.get("stream_type") == "SNAPSHOT",
    )


def decode_line(line: bytes | str) -> Event:
    try:
        rec = json.loads(line, parse_float=str, parse_int=int)
    except (ValueError, TypeError) as exc:
        raise RecordError(f"not JSON: {exc}") from exc
    if not isinstance(rec, dict):
        raise RecordError("record is not an object")
    market, received = rec.get("market"), rec.get("received_at")
    if not isinstance(market, str) or not market or not isinstance(received, str):
        raise RecordError("record without received_at or market")
    at = parse_time_ns(received)
    kind = rec.get("kind")
    if kind == "orderbook":
        b = _book(rec.get("raw"), market, at)
        return (
            Event("book", market, at, book=b)
            if b
            else Event("refused", market, at, reason="orderbook")
        )
    if kind == "trade":
        t = _trade(rec.get("raw"), market, at)
        return (
            Event("trade", market, at, trade=t)
            if t
            else Event("refused", market, at, reason="trade")
        )
    if kind in ("gap", "connected"):
        return Event(kind, market, at, reason=str(rec.get("reason") or ""))
    return Event("other", market, at)


def day_path(root: Path, day: date, market: str) -> Path | None:
    """The recorder file of ``market`` for UTC ``day``: the closed ``.gz`` if
    present, else the open ``.jsonl``; None if neither exists."""
    base = Path(root) / "upbit" / day.isoformat()
    for name in (f"{market}.jsonl.gz", f"{market}.jsonl"):
        p = base / name
        if p.is_file():
            return p
    return None


def iter_file(path: Path) -> Iterator[Event]:
    opener = gzip.open if path.name.endswith(".gz") else open
    with opener(path, "rb") as fh:  # type: ignore[operator]
        for n, line in enumerate(fh, 1):
            if not line.strip():
                continue
            try:
                yield decode_line(line)
            except RecordError as exc:
                raise RecordError(f"{path} line {n}: {exc}") from exc


def day_range(first: date, last: date) -> list[date]:
    out, d = [], first
    while d <= last:
        out.append(d)
        d += timedelta(days=1)
    return out


def iter_market(
    root: Path, market: str, days: list[date], missing: list[str]
) -> Iterator[Event]:
    """Events of ``market`` over ``days`` in file order. A day without a file
    is a gap: a synthetic ``gap`` event at that day's 00:00 UTC is yielded and
    the day is appended to ``missing``."""
    from datetime import datetime

    for d in days:
        p = day_path(root, d, market)
        if p is None:
            missing.append(d.isoformat())
            start = int(datetime(d.year, d.month, d.day, tzinfo=UTC).timestamp()) * NS
            yield Event("gap", market, start, reason="missing_file")
            continue
        yield from iter_file(p)
