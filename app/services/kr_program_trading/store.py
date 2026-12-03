"""Append-only persistence for KR program-trading observations (hk 8035).

The only writer. For each natural key the next revision is inserted only when the content
digest differs from the latest stored revision, so A -> B -> A records the return to A.
A per-key transaction advisory lock serializes concurrent writers for the same key.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.kr_program_trading import KRProgramTradingObservation as Model
from app.services.kr_program_trading.rows import (
    AMOUNT_UNIT,
    SOURCE,
    ProgramObservation,
)

BASIS = {"TIME": "provisional", "DATE": "daily"}


def revision_lock_key(observation: ProgramObservation) -> str:
    market, venue, bizdate, period, bucket = observation.key
    return (
        f"kr_program_trading:{market}:{venue}:{bizdate.isoformat()}:{period}:{bucket}"
    )


def next_revision(
    latest_seq: int | None, latest_digest: str | None, digest: str
) -> int | None:
    """Return the revision to insert, or ``None`` when the latest revision already matches."""
    if latest_seq is None:
        return 1
    if latest_digest == digest:
        return None
    return latest_seq + 1


async def insert_observations(
    session: AsyncSession,
    items: Sequence[tuple[ProgramObservation, datetime]],
    *,
    batch_id: str,
) -> dict[str, int]:
    counts = {"inserted": 0, "unchanged": 0}
    for observation, received_at in items:
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": revision_lock_key(observation)},
        )
        market, venue, bizdate, period, bucket = observation.key
        latest = (
            await session.execute(
                select(Model.revision_seq, Model.payload_sha256)
                .where(
                    Model.market == market,
                    Model.venue == venue,
                    Model.bizdate == bizdate,
                    Model.period_type == period,
                    Model.time_bucket == bucket,
                )
                .order_by(Model.revision_seq.desc())
                .limit(1)
            )
        ).first()
        revision = next_revision(
            latest.revision_seq if latest else None,
            latest.payload_sha256 if latest else None,
            observation.payload_sha256,
        )
        if revision is None:
            counts["unchanged"] += 1
            continue
        values: dict[str, Any] = {
            "market": market,
            "venue": venue,
            "bizdate": bizdate,
            "period_type": period,
            "time_bucket": bucket,
            "revision_seq": revision,
            "basis": BASIS[period],
            **observation.values,
            "amount_unit": AMOUNT_UNIT,
            "source": SOURCE,
            "payload_sha256": observation.payload_sha256,
            "batch_id": batch_id,
            "first_received_at": received_at,
        }
        result = await session.execute(
            insert(Model).values(values).on_conflict_do_nothing()
        )
        if int(result.rowcount or 0) != 1:
            # The advisory lock makes a duplicate revision impossible; fail closed if not.
            raise RuntimeError("kr_program_trading revision conflict")
        counts["inserted"] += 1
    await session.flush()
    return counts
