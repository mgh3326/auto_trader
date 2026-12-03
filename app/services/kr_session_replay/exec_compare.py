"""Paired one-share limit execution experiment (hk 8234)."""

from bisect import bisect_left, bisect_right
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


def arm_expiry(entry: Entry, closes_at: datetime) -> datetime:
    return min(entry.expires_at, closes_at - timedelta(minutes=5))


def replay(
    entry: Entry,
    tape: QuoteTape,
    *,
    opens_at: datetime,
    closes_at: datetime,
    observed_at: datetime,
) -> tuple[Decimal | None, tuple[tuple[Decimal | None, FillCheck], ...]]:
    end = arm_expiry(entry, closes_at)
    start = entry.decided_at
    if not opens_at <= start < end or observed_at <= start:
        raise ValueError("decision outside the replay window")
    observed_end = min(end, observed_at)
    evidence = tape.evidence or {}
    quotes = tuple(
        sorted(
            (
                quote
                for quote in tape.quotes
                if quote.venue == NTX
                and opens_at <= quote.received_at < closes_at
                and quote.received_at <= observed_at
            ),
            key=lambda quote: quote.received_at,
        )
    )
    receipts = [quote.received_at for quote in quotes]
    end_index = bisect_left(receipts, end)
    seal = receipts[end_index] if end_index < len(receipts) else None
    rejected = tuple(
        marker
        for marker in evidence.get("comparison_rejected_at", ())
        if opens_at <= marker < closes_at and marker <= observed_at
    )
    resyncs = tuple(
        marker
        for marker in tape.resyncs
        if opens_at <= marker < closes_at and marker <= observed_at
    )
    if seal is not None and seal > end:
        last_before_expiry = receipts[end_index - 1] if end_index else opens_at
        if any(
            last_before_expiry <= marker <= seal for marker in (*rejected, *resyncs)
        ):
            seal = None

    standing_index = bisect_right(receipts, start)
    standing_at = receipts[standing_index - 1] if standing_index else opens_at
    reconnect_overlap = False
    for marker in resyncs:
        before = bisect_left(receipts, marker)
        after = bisect_right(receipts, marker)
        gap_start = receipts[before - 1] if before else opens_at
        gap_end = receipts[after] if after < len(receipts) else None
        if gap_start < observed_end and (gap_end is None or gap_end > start):
            reconnect_overlap = True
            break

    if (
        evidence.get("rejected")
        or evidence.get("untimed_comparison_gap")
        or any(standing_at <= marker <= observed_end for marker in rejected)
        or reconnect_overlap
    ):
        unknown = FillCheck(UNDETERMINABLE, "unverified_tape_coverage")
        return None, ((None, unknown), (None, unknown))
    # The seal can establish coverage without contributing a price.
    coverage = (
        seal if seal is not None else (receipts[end_index - 1] if end_index else None)
    )
    tape = replace(tape, quotes=quotes[:end_index], covered_until=coverage, resyncs=())
    line = timeline(tape, after=start, before=observed_end, standing_from=opens_at)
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
        if check.status == NOT_FILLABLE and seal is None:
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
