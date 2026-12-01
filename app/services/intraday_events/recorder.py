"""Manual record-only orchestration over existing stored evidence."""

from collections import Counter, defaultdict
from collections.abc import Iterator
from dataclasses import asdict, replace
from datetime import date, datetime, time, timedelta
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.intraday_events.detect import (
    Policy,
    attach_evidence,
    price_events,
)
from app.services.intraday_events.inputs import (
    read_bars,
    read_closes,
    read_disclosure_evidence,
    with_book,
)
from app.services.intraday_events.model import KST, Event
from app.services.intraday_events.store import (
    append_event,
    append_revision,
    append_run,
    lock_scope,
    recorded_events,
)
from app.services.kr_session_replay.book_tape import read_book_tape
from app.services.market_events.session_calendar import previous_trading_session

_SCOPE = "prospective"


def _line(event: Event) -> str:
    stamp = (
        event.event_time.isoformat()
        if event.event_time
        else f"{event.event_date} (시각 미확정)"
    )
    receipt = (
        event.first_received_at.isoformat() if event.first_received_at else "unknown"
    )
    outcome = event.outcome + (f"/{event.reason}" if event.reason else "")
    venue = f" ({event.venue})" if event.venue else ""
    return (
        f"{event.symbol}{venue} | {stamp} | {receipt} | {event.detected_at.isoformat()}"
        f" | {outcome} | none [event_id={event.event_id}]"
    )


def plan_ranges(
    start: datetime, end: datetime, invoked_at: datetime
) -> Iterator[tuple[datetime, datetime]]:
    """Yield nonempty half-open KST ranges bounded by the invocation."""
    start = start.astimezone(KST)
    end = min(end, invoked_at).astimezone(KST)
    while start < end:
        midnight = datetime.combine(start.date() + timedelta(days=1), time.min, KST)
        stop = min(midnight, end)
        yield start, stop
        start = stop


async def record_day(
    db: AsyncSession,
    day: date,
    start: datetime,
    end: datetime,
    detected: datetime,
    policy: Policy,
    tape_root: Path | None,
) -> list[str]:
    midnight = datetime.combine(day, time.min, KST)
    if not midnight <= start < end <= min(midnight + timedelta(days=1), detected):
        raise ValueError("Recorder requires a nonempty range within one KST day")
    await lock_scope(db, _SCOPE, day)
    prev_day = previous_trading_session("kr", day)
    previous, raw_closes = (
        await read_closes(db, prev_day, day, detected) if prev_day else ({}, {})
    )
    bars = await read_bars(db, day=day, end=end, detected=detected)
    evaluations: list[tuple[str, datetime, str]] = []
    events, revisions = price_events(
        bars,
        previous,
        detected,
        policy,
        scope=_SCOPE,
        comparison_closes=raw_closes,
        evaluations=evaluations,
    )
    symbols = sorted({bar.symbol for bar in bars})
    tapes = read_book_tape(tape_root, day, symbols) if tape_root else {}
    originals = {
        event.event_id: event for event in await recorded_events(db, _SCOPE, day)
    }
    recorded = {
        key: event
        for key, event in originals.items()
        if event.detected_at <= detected
        and (
            start <= event.event_time < end
            if event.event_time is not None
            else event.kind == "disclosure"
        )
    }
    suppressed = []
    for event in events:
        if event.event_time is None or not start <= event.event_time < end:
            continue
        if event.event_id in originals:
            continue
        if event.reason:
            suppressed.append(event)
            continue
        event = replace(
            event,
            payload=event.payload | {"previous_krx_close_date": prev_day},
        )
        event = with_book(event, tapes.get(event.symbol), policy.book_seconds)
        recorded[event.event_id] = await append_event(db, _SCOPE, event)

    for revision in revisions:
        parent = recorded.get(revision.event_id) or originals.get(revision.event_id)
        if (
            parent is not None
            and parent.detected_at <= detected
            and start <= revision.payload["crossing_time"] < end
        ):
            await append_revision(db, revision)

    evidence = await read_disclosure_evidence(
        db,
        _SCOPE,
        floor=prev_day or day,
        day=day,
        detected=detected,
    )
    for event in evidence:
        if (
            event.event_id in originals
            or event.event_date != day
            or (event.event_time is not None and not start <= event.event_time < end)
        ):
            continue
        if event.reason:
            suppressed.append(event)
        elif event.payload["category"] is not None:
            recorded[event.event_id] = await append_event(db, _SCOPE, event)

    if prev_day:
        by_symbol = defaultdict(list)
        for item in evidence:
            by_symbol[item.symbol].append(item)
        lower = datetime.combine(prev_day, time(15, 30), KST)
        for event in recorded.values():
            if event.kind != "price":
                continue
            for item in by_symbol[event.symbol]:
                revision = attach_evidence(event, item, lower, policy)
                if revision:
                    await append_revision(db, revision)

    counts = defaultdict(Counter)
    for symbol, instant, reason in evaluations:
        if start <= instant < end:
            counts[symbol][reason] += 1
    await append_run(
        db,
        _SCOPE,
        start,
        end,
        detected,
        {
            "policy": asdict(policy),
            "eligibility": {"status": "unknown", "reason": "not_evaluated"},
            "evaluation_outcomes": dict(counts),
            "suppressed": [asdict(event) for event in suppressed],
            "disclosure_coverage": {
                "status": "unknown",
                "reason": "no_completeness_signal",
            },
        },
    )
    return [
        _line(event)
        for event in sorted(
            [*recorded.values(), *suppressed],
            key=lambda event: (
                event.event_date,
                event.event_time is None,
                event.event_time,
                event.symbol,
            ),
        )
    ]
