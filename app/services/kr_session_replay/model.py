"""Value types of the KR session replay (hk 7589).

Every price, size and amount is a ``Decimal``; every instant is timezone
aware. A value the store does not prove is ``None`` with a reason, never zero.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal

#: Stored venue labels of ``research.kr_candles_1m`` (KIS market code J / NX).
KRX = "KRX"
NTX = "NTX"


@dataclass(frozen=True, slots=True)
class MinuteBar:
    """One stored 1-minute bar with its hk 6757 auction revision kept apart.

    ``start`` is the bar start (UTC). ``retrieved_at`` is the first receipt
    of the original row; ``revised_at`` is when the auction revision (if any)
    was stored. The revised values are separate so a reader can apply them
    only when the revision was known at its decision time.
    """

    start: datetime
    venue: str
    segment: str
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    retrieved_at: datetime
    source: str
    batch_id: str | None = None
    revised_open: Decimal | None = None
    revised_high: Decimal | None = None
    revised_low: Decimal | None = None
    revised_close: Decimal | None = None
    revised_volume: Decimal | None = None
    revised_at: datetime | None = None

    def known_at(
        self, moment: datetime | None
    ) -> tuple[Decimal, Decimal, Decimal, Decimal, Decimal, str]:
        """OHLCV as known at ``moment`` (``None`` = everything stored now).

        Returns ``(open, high, low, close, volume, basis)`` where ``basis`` is
        ``revision`` or ``original``.
        """
        revised = (
            self.revised_open,
            self.revised_high,
            self.revised_low,
            self.revised_close,
            self.revised_volume,
        )
        if (
            self.revised_at is not None
            and (moment is None or self.revised_at <= moment)
            and all(value is not None for value in revised)
        ):
            o, h, low, c, v = revised
            return o, h, low, c, v, "revision"  # type: ignore[return-value]
        return self.open, self.high, self.low, self.close, self.volume, "original"


@dataclass(frozen=True, slots=True)
class DailyRevision:
    """The first ``kr_candles_1d_revisions`` row written after a cutoff.

    Its ``prev_*`` values are what the row held just before that write, and
    ``prev_ingested_at`` is when those values had been written (hk 7095).
    """

    prev_open: Decimal
    prev_high: Decimal
    prev_low: Decimal
    prev_close: Decimal
    prev_volume: Decimal
    prev_ingested_at: datetime
    observed_at: datetime


@dataclass(frozen=True, slots=True)
class DailyBar:
    """One stored ``public.kr_candles_1d`` KRX row with its write clocks.

    ``next_revision`` is the first logged revision after the reader's cutoff,
    if any; it lets a value rewritten after the cutoff be recovered.
    """

    time: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal | None
    ingested_at: datetime | None
    first_received_at: datetime | None
    next_revision: DailyRevision | None = None


@dataclass(frozen=True, slots=True)
class OfficialClose:
    """``public.krx_official_daily`` close for the session (hk 6586)."""

    close: Decimal | None
    first_received_at: datetime
    open: Decimal | None = None
    high: Decimal | None = None
    low: Decimal | None = None
    volume: Decimal | None = None
    turnover: Decimal | None = None


@dataclass(frozen=True, slots=True)
class BookLevel:
    price: Decimal
    quantity: Decimal


@dataclass(frozen=True, slots=True)
class Quote:
    """One stored order-book snapshot of one venue, best level first.

    ``received_at`` is when the recorder received it (UTC);
    ``provider_time`` is the exchange clock ``HHMMSS`` (KST) carried in the
    frame, kept as text.
    """

    received_at: datetime
    venue: str
    bids: tuple[BookLevel, ...]
    asks: tuple[BookLevel, ...]
    provider_time: str | None = None


@dataclass(frozen=True, slots=True)
class QuoteTape:
    """The recorded NXT books of one symbol, with what the recording covers.

    ``status`` is ``available`` (a recorded tape was read) or ``none`` (no
    tape: every fill is ``undeterminable`` with ``reason``).

    ``resyncs`` are the receipt times of the recorder's reconnect markers that
    apply to this symbol: no book is known between the last book before one
    and the next book after it. ``covered_until`` is the last receipt time of
    any row in the files read; after it nothing is known. ``None`` means the
    coverage is unknown and nothing after the last book is treated as known.
    A receipt in ``rejected_books`` invalidates the book from that receipt until
    the next valid book for the symbol.
    """

    status: str
    reason: str | None
    quotes: tuple[Quote, ...] = ()
    evidence: dict | None = None
    resyncs: tuple[datetime, ...] = ()
    covered_until: datetime | None = None
    rejected_books: tuple[datetime, ...] = ()


__all__ = [
    "KRX",
    "NTX",
    "BookLevel",
    "DailyBar",
    "DailyRevision",
    "MinuteBar",
    "OfficialClose",
    "Quote",
    "QuoteTape",
]
