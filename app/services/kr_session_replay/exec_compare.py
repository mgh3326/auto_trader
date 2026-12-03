"""Paired one-share limit execution experiment (hk 8234)."""

from collections.abc import Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal

from app.services.kr_session_replay.fill_check import (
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
    evidence = tape.evidence or {}
    if evidence.get("rejected") or evidence.get("comparison_envelope_uncertain"):
        unknown = FillCheck(UNDETERMINABLE, "unverified_tape_coverage")
        return None, ((None, unknown), (None, unknown))
    tape = replace(
        tape,
        covered_until=max(
            (quote.received_at for quote in tape.quotes if quote.venue == NTX),
            default=None,
        ),
    )
    observed_end = min(end, observed_at)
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
    return ask, tuple(
        (
            price,
            limit_check(
                tape,
                side="buy",
                limit=price,
                quantity=Decimal(1),
                after=start,
                before=observed_end,
                standing_from=opens_at,
                session_complete=observed_at >= end,
            ),
        )
        for price in arm_prices(entry, ask)
    )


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
