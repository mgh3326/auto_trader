"""Immutable price input prefixes stored with recorder coverage."""

from dataclasses import asdict, replace
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.intraday_events.detect import MINUTE, Bar, PriceContext, price_context

_SEALS = text("""
    SELECT coverage->'price_seal' FROM review.intraday_event_runs
    WHERE scope = :scope AND range_start >= :start AND range_start < :end
      AND coverage ? 'price_seal'
    ORDER BY stored_at, run_id
""")

_LEGACY = text("""
    SELECT EXISTS (
        SELECT 1 FROM review.intraday_events
        WHERE scope = :scope AND event_date = :day AND kind = 'price'
    )
""")


def _bar(record: dict) -> Bar:
    values = dict(record)
    context = dict(values.pop("context"))
    for key in ("opening", "close", "volume", "turnover"):
        if values[key] is not None:
            values[key] = Decimal(values[key])
    for key in ("start", "received_at"):
        if values[key] is not None:
            values[key] = datetime.fromisoformat(values[key])
    for key in ("verified_close", "comparison_close", "session_open"):
        if context[key] is not None:
            context[key] = Decimal(context[key])
    for key in ("opener_received_at", "evaluated_at"):
        if context[key] is not None:
            context[key] = datetime.fromisoformat(context[key])
    return Bar(**values, context=PriceContext(**context))


async def read_seals(db: AsyncSession, scope: str, midnight: datetime):
    seals = (
        (
            await db.execute(
                _SEALS,
                {
                    "scope": scope,
                    "start": midnight,
                    "end": midnight + timedelta(days=1),
                },
            )
        )
        .scalars()
        .all()
    )
    if not seals and await db.scalar(_LEGACY, {"scope": scope, "day": midnight.date()}):
        return None
    return seals


def apply_seals(
    seals,
    bars,
    midnight,
    end,
    cutoff,
    policy_hash,
    policy,
    previous,
    comparison,
    eligibility,
):
    prefix_end = midnight
    frozen = []
    for seal in seals:
        if seal["policy_hash"] != policy_hash:
            raise ValueError("Intraday policy changed within a sealed prospective day")
        prefix_end = max(prefix_end, datetime.fromisoformat(seal["end"]))
        frozen.extend(_bar(row) for row in seal["bars"])
    opens = {bar.stream: bar for bar in bars if bar.is_opener}
    current = {(bar.stream, bar.start, bar.source_id): bar for bar in bars}
    ready = [
        replace(
            bar,
            correction=current.get(
                (bar.stream, bar.start, bar.source_id), bar
            ).correction,
        )
        for bar in frozen
        if bar.start < end
    ]
    accepted = []
    pending = []
    for bar in bars:
        if bar.start < prefix_end:
            continue
        deadline = bar.start + MINUTE + timedelta(seconds=policy.receipt_seconds)
        if deadline > cutoff:
            pending.append(bar)
            continue
        context = price_context(
            bar, opens.get(bar.stream), previous, comparison, eligibility, deadline
        )
        context = replace(context, evaluated_at=cutoff)
        ready.append(replace(bar, context=context))
        accepted.append(asdict(replace(bar, context=context, correction=None)))
    seal_end = min(
        end,
        cutoff.replace(second=0, microsecond=0)
        - timedelta(seconds=policy.receipt_seconds),
    )
    delta = (
        {"end": seal_end, "policy_hash": policy_hash, "bars": accepted}
        if seal_end > prefix_end
        else None
    )
    return ready, pending, delta
