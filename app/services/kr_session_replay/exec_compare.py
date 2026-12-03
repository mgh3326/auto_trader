"""Paired one-share limit execution experiment (hk 8234)."""

from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal

from app.services.kr_session_replay.fill_check import (
    NOT_FILLABLE,
    UNDETERMINABLE,
    FillCheck,
    limit_check,
    timeline,
)
from app.services.kr_session_replay.model import NTX, MinuteBar, QuoteTape

STRATEGY = "exec.passive_vs_marketable.v1"
ARMS = ("passive", "marketable")
MAX_QUOTE_AGE = timedelta(seconds=10)


@dataclass(frozen=True)
class Entry:
    plan_id: int
    symbol: str
    price: Decimal
    upper: Decimal
    decided_at: datetime
    expires_at: datetime


def arm_prices(entry: Entry, ask: Decimal) -> tuple[Decimal, Decimal]:
    if not all(
        value.is_finite() and value > 0 for value in (entry.price, entry.upper, ask)
    ):
        raise ValueError("invalid order price")
    if entry.price > entry.upper:
        raise ValueError("order price exceeds the plan cap")
    return entry.price, min(ask, entry.upper)


def replay(
    entry: Entry,
    tape: QuoteTape,
    *,
    opens_at: datetime,
    closes_at: datetime,
    observed_at: datetime,
) -> tuple[Decimal | None, tuple[tuple[Decimal | None, FillCheck], ...]]:
    end = min(entry.expires_at, closes_at)
    start = entry.decided_at
    if not opens_at <= start < end or observed_at <= start:
        raise ValueError("decision outside the replay window")
    observed_end = min(end, observed_at)
    evidence = tape.evidence or {}
    quotes = tuple(
        quote
        for quote in tape.quotes
        if quote.venue == NTX
        and opens_at <= quote.received_at < closes_at
        and quote.received_at <= observed_end
    )
    coverage = max((quote.received_at for quote in quotes), default=None)
    resyncs = tuple(
        marker
        for marker in tape.resyncs
        if opens_at <= marker < closes_at and marker <= observed_end
    )
    tape = replace(tape, quotes=quotes, covered_until=coverage, resyncs=resyncs)
    line = timeline(tape, after=start, before=observed_end, standing_from=opens_at)
    standing_at = max(
        (quote.received_at for quote in quotes if quote.received_at <= start),
        default=opens_at,
    )
    if (
        evidence.get("rejected")
        or evidence.get("untimed_comparison_gap")
        or any(
            standing_at <= marker < closes_at and marker <= observed_end
            for marker in evidence.get("comparison_rejected_at", ())
        )
        or any(
            gap.reason == "resync_gap_in_window"
            and gap.start < observed_end
            and (gap.end is None or gap.end > start)
            for gap in line.unknown
        )
    ):
        unknown = FillCheck(UNDETERMINABLE, "unverified_tape_coverage")
        return None, ((None, unknown), (None, unknown))
    ask = None
    if tape.status == "available" and line.events and line.events[0].at == start:
        quote = line.events[0].quote
        if start - quote.received_at <= MAX_QUOTE_AGE:
            ask = min(
                (level.price for level in quote.asks if level.quantity > 0),
                default=None,
            )
    if ask is None:
        unknown = FillCheck(UNDETERMINABLE, "missing_fresh_decision_ask")
        return None, ((None, unknown), (None, unknown))
    checks = []
    for price in arm_prices(entry, ask):
        check = limit_check(
            tape,
            side="buy",
            limit=price,
            quantity=Decimal(1),
            after=start,
            before=observed_end,
            standing_from=opens_at,
            session_complete=observed_at >= end,
        )
        # A book before the deadline cannot answer for the remaining interval.
        # An exact expiry snapshot seals the window but cannot itself fill it.
        if check.status == NOT_FILLABLE and coverage != end:
            check = FillCheck(UNDETERMINABLE, "no_book_at_expiry")
        checks.append((price, check))
    return ask, tuple(checks)


def outcome(
    *,
    status: str,
    decision_price: Decimal | None,
    fill_at: datetime | None,
    fill_price: Decimal | None,
    bars: Iterable[MinuteBar],
    closes_at: datetime,
    next_close: Decimal | None,
) -> dict[str, Decimal | None]:
    # Minute bars are keyed by start. Match exact elapsed-minute endpoints and
    # leave gaps null, rather than using the close of a later bar.
    prices = {bar.start: bar.close for bar in bars if bar.venue == NTX}
    close = prices.get(closes_at - timedelta(minutes=1))

    def move(price: Decimal | None, reference: Decimal | None) -> Decimal | None:
        return None if price is None or reference is None else price - reference

    # Minute buckets use the wall-clock minute, including for nanosecond receipts.
    fill_minute = (
        datetime(
            fill_at.year,
            fill_at.month,
            fill_at.day,
            fill_at.hour,
            fill_at.minute,
            tzinfo=fill_at.tzinfo,
        )
        if fill_at is not None
        else None
    )
    drift = (
        tuple(
            move(
                prices.get(fill_minute + timedelta(minutes=minutes)),
                fill_price,
            )
            if fill_at + timedelta(minutes=minutes) < closes_at
            else None
            for minutes in (5, 30)
        )
        if status == "fillable" and fill_at is not None and fill_minute is not None
        else (None, None)
    )
    return {
        "missed_close": move(close, decision_price)
        if status == "not_fillable"
        else None,
        "missed_d1": move(next_close, decision_price)
        if status == "not_fillable"
        else None,
        "drift_5m": drift[0],
        "drift_30m": drift[1],
        "drift_close": move(close, fill_price) if status == "fillable" else None,
    }
