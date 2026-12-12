"""Rebuild one KR session day from stored minute bars (hk 7589).

Pure: no clock, no database. Windows are KST on the bar START and the stored
venue label is the venue (``KRX`` = KIS market code J, ``NTX`` = NX):

* ``krx_regular_close`` — the KRX 15:30 single-price auction bar (hk 6757
  revision preferred) cross-checked with ``krx_official_daily``.
* ``window_1540_1600`` — bars starting 15:40-15:59. The stored session label
  is ``UNKNOWN`` (hk 6298: the KIS minute frame has no field that tells an NXT
  continuous trade from the KRX closing-price trade). They are separated here
  by venue and by the KRX official close: a KRX bar is the closing-price
  trade; an NTX bar with any price other than the official close cannot be a
  closing-price trade and is ``nxt_continuous``; an NTX bar entirely at the
  official close stays ``ambiguous_at_close_price``.
* ``nxt_after`` — NTX 16:00-20:00 (``NXT_POST``).
* ``krx_after`` — KRX 16:00-20:00 (``KRX_AFTER``), reported for completeness.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from app.services.kr_session_replay.model import (
    KRX,
    NTX,
    MinuteBar,
    OfficialClose,
)

KST = ZoneInfo("Asia/Seoul")

KRX_AUCTION_START = time(15, 30)
NXT_NO_SESSION_START = time(15, 20)
CLOSING_WINDOW_START = time(15, 40)
AFTER_START = time(16, 0)
AFTER_END = time(20, 0)

#: Closed labels of a 15:40-16:00 bar.
NXT_CONTINUOUS = "nxt_continuous"
AMBIGUOUS_AT_CLOSE = "ambiguous_at_close_price"
UNCLASSIFIED_NO_CLOSE = "unclassified_no_official_close"
KRX_CLOSING_PRICE_TRADE = "krx_closing_price_trade"
KRX_OFF_CLOSE_PRICE = "krx_price_differs_from_close"


def kst(moment: datetime) -> datetime:
    return moment.astimezone(KST)


def at_kst(day: date, clock: time) -> datetime:
    return datetime.combine(day, clock, tzinfo=KST).astimezone(UTC)


def iso_kst(moment: datetime | None) -> str | None:
    return None if moment is None else kst(moment).isoformat()


def dec(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


def _in(bar: MinuteBar, day: date, start: time, end: time) -> bool:
    local = kst(bar.start)
    return local.date() == day and start <= local.time() < end


def bars_between(
    bars: Iterable[MinuteBar], day: date, venue: str, start: time, end: time
) -> list[MinuteBar]:
    return sorted(
        (bar for bar in bars if bar.venue == venue and _in(bar, day, start, end)),
        key=lambda bar: bar.start,
    )


def summarize(bars: Sequence[MinuteBar], *, minutes_in_window: int) -> dict[str, Any]:
    """Stored-bar summary of one window. Absent minutes are not called missing.

    A KIS minute frame omits a minute without a trade, so a minute with no row
    is reported as ``minutes_without_row``: no trade and not collected look
    the same here.
    """
    if not bars:
        return {
            "rows": 0,
            "minutes_in_window": minutes_in_window,
            "minutes_without_row": minutes_in_window,
            "readiness": "no_stored_bars",
        }
    highest = max(bars, key=lambda bar: (bar.high, -bar.start.timestamp()))
    lowest = min(bars, key=lambda bar: (bar.low, bar.start.timestamp()))
    last = bars[-1]
    latencies = [
        (bar.retrieved_at - (bar.start + timedelta(minutes=1))).total_seconds()
        for bar in bars
        if bar.retrieved_at is not None
    ]
    return {
        "rows": len(bars),
        "minutes_in_window": minutes_in_window,
        "minutes_without_row": max(minutes_in_window - len(bars), 0),
        "readiness": "stored",
        "first_bar_start": iso_kst(bars[0].start),
        "last_bar_start": iso_kst(last.start),
        "open": dec(bars[0].open),
        "high": dec(highest.high),
        "high_bar_start": iso_kst(highest.start),
        "low": dec(lowest.low),
        "low_bar_start": iso_kst(lowest.start),
        "close": dec(last.close),
        "close_bar_start": iso_kst(last.start),
        "volume": dec(sum((bar.volume for bar in bars), Decimal(0))),
        "max_receipt_latency_s": max(latencies, default=None),
        "backfilled_rows": sum(
            1 for bar in bars if bar.batch_id and "backfill" in bar.batch_id.lower()
        ),
    }


def krx_regular_close(
    bars: Sequence[MinuteBar], day: date, official: OfficialClose | None
) -> dict[str, Any]:
    """The KRX 15:30 single-price close and its agreement with KRX's own file."""
    auction = next(
        (
            bar
            for bar in bars
            if bar.venue == KRX
            and kst(bar.start).date() == day
            and kst(bar.start).time() == KRX_AUCTION_START
        ),
        None,
    )
    revision = None
    original = None
    if auction is not None:
        original = auction.close
        revision = auction.revised_close if auction.revised_at is not None else None
    official_close = official.close if official is not None else None

    if revision is not None:
        close, basis = revision, "auction_revision"
    elif official_close is not None:
        close, basis = official_close, "krx_official_daily"
    elif original is not None:
        close, basis = original, "unrevised_auction_bar"
    else:
        close, basis = None, "missing"

    proofs = [value for value in (revision, official_close) if value is not None]
    if len(proofs) == 2:
        agreement = "agree" if proofs[0] == proofs[1] else "disagree"
    elif len(proofs) == 1:
        agreement = "one_source"
    else:
        agreement = "unconfirmed"
    return {
        "close": dec(close),
        "basis": basis,
        "confirmed": agreement in ("agree", "one_source")
        and basis != "unrevised_auction_bar",
        "agreement": agreement,
        "auction_bar_close": dec(original),
        "auction_bar_retrieved_at": iso_kst(auction.retrieved_at) if auction else None,
        "auction_revision_close": dec(revision),
        "auction_revised_at": iso_kst(auction.revised_at) if auction else None,
        "official_daily_close": dec(official_close),
        "official_daily_first_received_at": iso_kst(official.first_received_at)
        if official is not None
        else None,
    }


def close_reference(section: dict[str, Any]) -> tuple[Decimal | None, str | None]:
    """The close the 15:40-16:00 split is judged against.

    KRX's own daily file wins when present (the stated rule is "the KRX
    official close"), even when a KIS auction revision disagrees; the
    disagreement stays visible in ``krx_regular_close``. Without the file the
    stored auction revision is used; an unrevised auction bar is never used.
    """
    if section["official_daily_close"] is not None:
        return Decimal(section["official_daily_close"]), "krx_official_daily"
    if section["auction_revision_close"] is not None:
        return Decimal(section["auction_revision_close"]), "auction_revision"
    return None, None


def classify_closing_window(bar: MinuteBar, close_ref: Decimal | None) -> str:
    prices = {bar.open, bar.high, bar.low, bar.close}
    if bar.venue == KRX:
        if close_ref is None:
            return UNCLASSIFIED_NO_CLOSE
        return KRX_CLOSING_PRICE_TRADE if prices == {close_ref} else KRX_OFF_CLOSE_PRICE
    if close_ref is None:
        return UNCLASSIFIED_NO_CLOSE
    return AMBIGUOUS_AT_CLOSE if prices == {close_ref} else NXT_CONTINUOUS


def closing_window(
    bars: Sequence[MinuteBar],
    day: date,
    close_ref: Decimal | None,
    close_ref_basis: str | None = None,
) -> dict[str, Any]:
    """15:40-16:00, split by venue and by the official close."""
    labelled: list[dict[str, Any]] = []
    for venue in (KRX, NTX):
        for bar in bars_between(bars, day, venue, CLOSING_WINDOW_START, AFTER_START):
            labelled.append(
                {
                    "bar_start": iso_kst(bar.start),
                    "venue": venue,
                    "stored_segment": bar.segment,
                    "label": classify_closing_window(bar, close_ref),
                    "open": dec(bar.open),
                    "high": dec(bar.high),
                    "low": dec(bar.low),
                    "close": dec(bar.close),
                    "volume": dec(bar.volume),
                }
            )
    counts: dict[str, int] = {}
    for row in labelled:
        counts[row["label"]] = counts.get(row["label"], 0) + 1
    nxt_proven = [
        bar
        for bar in bars_between(bars, day, NTX, CLOSING_WINDOW_START, AFTER_START)
        if classify_closing_window(bar, close_ref) == NXT_CONTINUOUS
    ]
    stray = bars_between(bars, day, NTX, NXT_NO_SESSION_START, CLOSING_WINDOW_START)
    return {
        "close_reference": dec(close_ref),
        "close_reference_basis": close_ref_basis,
        "label_counts": counts,
        "nxt_continuous_summary": summarize(nxt_proven, minutes_in_window=20),
        "ntx_rows_in_no_session_gap_1520_1540": len(stray),
        "bars": labelled,
    }


def reconstruct(
    bars: Sequence[MinuteBar], day: date, official: OfficialClose | None
) -> dict[str, Any]:
    close = krx_regular_close(bars, day, official)
    reference, basis = close_reference(close)
    return {
        "krx_regular_close": close,
        "window_1540_1600": closing_window(bars, day, reference, basis),
        "nxt_after": summarize(
            bars_between(bars, day, NTX, AFTER_START, AFTER_END), minutes_in_window=240
        ),
        "krx_after": summarize(
            bars_between(bars, day, KRX, AFTER_START, AFTER_END), minutes_in_window=240
        ),
    }


def first_touch(
    bars: Sequence[MinuteBar],
    price: Decimal,
    *,
    side: str,
    after: datetime,
    before: datetime,
) -> MinuteBar | None:
    """First bar starting in ``[after, before)`` whose range reaches ``price``.

    ``side='at_or_above'`` checks ``high >= price``, ``'at_or_below'`` checks
    ``low <= price``. A touch is evidence that the price printed, not a fill.
    """
    for bar in sorted(bars, key=lambda item: item.start):
        if not (after <= bar.start < before):
            continue
        if side == "at_or_above" and bar.high >= price:
            return bar
        if side == "at_or_below" and bar.low <= price:
            return bar
    return None


__all__ = [
    "AFTER_END",
    "AFTER_START",
    "AMBIGUOUS_AT_CLOSE",
    "KRX_CLOSING_PRICE_TRADE",
    "KST",
    "NXT_CONTINUOUS",
    "UNCLASSIFIED_NO_CLOSE",
    "at_kst",
    "bars_between",
    "classify_closing_window",
    "closing_window",
    "first_touch",
    "krx_regular_close",
    "reconstruct",
    "summarize",
]
