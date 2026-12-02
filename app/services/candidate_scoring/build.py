"""Shared point-in-time build and post-commit run notification."""

import asyncio
import logging
from collections.abc import Mapping
from datetime import datetime
from typing import Any
from uuid import UUID

from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.candidate_scoring.changes import receipt_digests
from app.services.candidate_scoring.policy import Market, Policy
from app.services.candidate_scoring.runs import append_run

logger = logging.getLogger(__name__)


async def pin_build_snapshot(db: AsyncSession) -> None:
    # The receipt baseline and the builder must see the same committed rows.
    await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))


async def build_run(
    db: AsyncSession,
    market: Market,
    cutoff: datetime,
    policy: Policy,
    trigger: Mapping[str, Any],
) -> UUID:
    """Build and append a snapshot in the caller's transaction."""
    from app.services.candidate_scoring.add_ons import AddOnInputs
    from app.services.candidate_scoring.inputs import load_candidates

    add_ons = AddOnInputs()
    universe, coverage, factor_sources = await load_candidates(
        db, market, cutoff, add_ons=add_ons
    )
    from app.services.candidate_scoring.early_rules import (
        INTRADAY_FACTORS,
        PAIR_MINUTES,
    )

    if any(INTRADAY_FACTORS.intersection(rules) for rules in policy.factors.values()):
        from app.services.candidate_scoring.early_detection import (
            with_intraday_features,
        )
        from app.services.candidate_scoring.early_store import (
            session_bounds,
            session_date,
        )

        bounds = session_bounds(market, session_date(market, cutoff))
        if bounds is not None and bounds[0] <= cutoff < bounds[1]:
            universe, _ = await with_intraday_features(
                db,
                market,
                cutoff,
                *bounds,
                universe,
                PAIR_MINUTES,
            )
    receipt_state = await receipt_digests(
        db, market, {row.symbol for board in universe.values() for row in board}, cutoff
    )
    return await append_run(
        db,
        market,
        cutoff,
        universe,
        policy,
        coverage,
        factor_sources,
        trigger=trigger,
        receipt_state=receipt_state,
        **({"add_ons": add_ons} if add_ons.accounts else {}),
    )


def run_stream(url: str) -> Redis:
    # XADD is not idempotent. A lost reply must not cause a second event.
    return Redis.from_url(url, retry=Retry(NoBackoff(), 0))


async def publish_run(
    redis: Redis, run_id: UUID, market: Market, cutoff: datetime, trigger_kind: str
) -> None:
    """Notify consumers of a committed run. The database remains authoritative."""
    try:
        async with asyncio.timeout(3):
            await redis.xadd(
                f"scoring:runs:{market}",
                {
                    "run_id": str(run_id),
                    "market": market,
                    "cutoff_at": cutoff.isoformat(),
                    "trigger_kind": trigger_kind,
                },
                maxlen=1000,
                approximate=True,
            )
    except Exception as exc:
        logger.warning(
            "candidate scoring publish failed market=%s run_id=%s error=%s",
            market,
            run_id,
            type(exc).__name__,
        )
