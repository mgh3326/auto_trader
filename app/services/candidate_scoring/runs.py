"""Immutable snapshots of candidate scoring inputs and results."""

from collections.abc import Mapping, Sequence
from datetime import datetime
from fractions import Fraction
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import bindparam, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.candidate_scoring.policy import Market, Policy
from app.services.candidate_scoring.ranking import (
    Candidate,
    CandidateResult,
    Observation,
    Side,
    rank_candidates,
)

_INSERT = text("""
    INSERT INTO review.candidate_scoring_runs (id, market, cutoff_at, payload)
    VALUES (:id, :market, :cutoff_at, :payload)
""").bindparams(bindparam("payload", type_=JSONB))


def _observation(item: Observation | None) -> dict[str, str] | None:
    if item is None:
        return None
    return {
        "value": str(item.value),
        "source": item.source,
        "event_at": item.event_at.isoformat(),
        "first_observed_at": item.first_observed_at.isoformat(),
    }


def _score(value: Fraction | None) -> str | None:
    return str(value) if value is not None else None


def _candidate(row: CandidateResult) -> dict[str, Any]:
    return {
        "symbol": row.symbol,
        "rank": row.rank,
        "score": _score(row.score),
        "exclusion": _observation(row.exclusion),
        "market_risk": _observation(row.market_risk),
        "market_risk_state": (
            "excluded"
            if row.exclusion is not None
            else "clear"
            if row.market_risk is not None
            else "unknown"
        ),
        "factors": {
            name: {
                "observation": _observation(item.observation),
                "percentile": _score(item.percentile),
                "reason": item.reason,
            }
            for name, item in row.factors.items()
        },
    }


def build_payload(
    universe: Mapping[Side, Sequence[Candidate]],
    cutoff: datetime,
    market: Market,
    policy: Policy,
) -> dict[str, Any]:
    return {
        "policy_version": policy.version,
        "cost_bps": str(policy.cost_bps[market]),
        "horizons": list(policy.horizons[market]),
        "rules": {
            side: {
                name: {"direction": rule.direction, "weight": str(rule.weight)}
                for name, rule in rules.items()
            }
            for side, rules in policy.factors.items()
        },
        **{
            side: [
                _candidate(row)
                for row in rank_candidates(universe[side], cutoff, rules)
            ]
            for side, rules in policy.factors.items()
        },
    }


async def append_run(
    db: AsyncSession,
    market: Market,
    cutoff: datetime,
    universe: Mapping[Side, Sequence[Candidate]],
    policy: Policy,
    coverage: Mapping[str, str],
) -> UUID:
    """Insert one scoring snapshot. The caller owns the transaction."""
    run_id = uuid4()
    await db.execute(
        _INSERT,
        {
            "id": run_id,
            "market": market,
            "cutoff_at": cutoff,
            "payload": {
                **build_payload(universe, cutoff, market, policy),
                "coverage": dict(coverage),
            },
        },
    )
    return run_id


async def read_run(
    db: AsyncSession, market: Market, run_id: UUID | None = None
) -> dict[str, Any] | None:
    base = """
        SELECT id, market, cutoff_at, stored_at, payload
        FROM review.candidate_scoring_runs
        WHERE market = :market
    """
    query = (
        base + " AND id = :id"
        if run_id is not None
        else base + " ORDER BY cutoff_at DESC, stored_at DESC, id DESC LIMIT 1"
    )
    row = (
        (await db.execute(text(query), {"market": market, "id": run_id}))
        .mappings()
        .one_or_none()
    )
    if row is None:
        return None
    return {
        "run_id": str(row["id"]),
        "market": row["market"],
        "cutoff_at": row["cutoff_at"].isoformat(),
        "stored_at": row["stored_at"].isoformat(),
        **row["payload"],
    }


def top_candidates(run: dict[str, Any], limit: int) -> dict[str, Any]:
    if not 1 <= limit <= 100:
        raise ValueError("limit must be in [1, 100]")
    return {
        **run,
        "buy": [row for row in run["buy"] if row["rank"] is not None][:limit],
        "sell": [row for row in run["sell"] if row["rank"] is not None][:limit],
    }
