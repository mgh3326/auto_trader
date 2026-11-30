"""Immutable snapshots of candidate scoring inputs and results."""

from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from fractions import Fraction
from typing import Any
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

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
from app.services.market_events.session_calendar import regular_session_bounds

_INSERT = text("""
    INSERT INTO review.candidate_scoring_runs (id, market, venue, session, cutoff_at, payload)
    VALUES (:id, :market, :venue, :session, :cutoff_at, :payload)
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


def run_context(market: Market, cutoff: datetime) -> dict[str, str]:
    venue = {"kr": "KRX", "us": "US", "upbit": "UPBIT", "binance": "BINANCE"}[market]
    session = "continuous"
    if market in ("kr", "us"):
        zone = ZoneInfo("Asia/Seoul" if market == "kr" else "America/New_York")
        bounds = regular_session_bounds(market, cutoff.astimezone(zone).date())
        if bounds is None:
            session = "closed"
        elif cutoff < bounds[0]:
            session = "pre_regular"
        elif cutoff < bounds[1]:
            session = "regular"
        else:
            session = "post_regular"
    return {"venue": venue, "session": session}


def _candidate(row: CandidateResult, side: Side) -> dict[str, Any]:
    return {
        "symbol": row.symbol,
        "rank": row.rank,
        "buy_strength": _score(row.score) if side == "buy" else None,
        "reduce_basis": _score(row.score) if side == "sell" else None,
        "reduce_basis_unknown_reason": row.score_unavailable_reason
        if side == "sell"
        else None,
        "score_unavailable_reason": row.score_unavailable_reason,
        "data_readiness": float(row.readiness) if row.readiness is not None else None,
        "pending_news": row.pending_news,
        "exclusion": _observation(row.exclusion),
        "exclusion_reason": "market_risk"
        if row.exclusion is not None
        else row.asset_exclusion,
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
    coverage: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    inapplicable = {
        "kr": set(),
        "us": {"investor_flow", "consensus_revision", "disclosure_direction"},
        "upbit": {
            "investor_flow",
            "consensus_revision",
            "disclosure_direction",
            "earnings_distance",
        },
        "binance": {
            "investor_flow",
            "consensus_revision",
            "disclosure_direction",
            "earnings_distance",
        },
    }[market]
    if market != "kr":
        inapplicable.add("common_preferred_comovement")
    holdings = {}
    if coverage is not None:
        holdings["holdings_snapshot_state"] = coverage.get(
            "holdings", "snapshot_unavailable"
        )
        oldest = coverage.get("holdings_oldest_observed_at")
        holdings["holdings_oldest_observed_at"] = oldest
        holdings["holdings_snapshot_stale"] = (
            None
            if oldest is None
            else cutoff - datetime.fromisoformat(oldest)
            > timedelta(days=policy.holdings_stale_after_days)
        )
    return {
        "policy_version": policy.version,
        "cost_bps": str(policy.cost_bps[market]),
        "horizons": list(policy.horizons[market]),
        "minimum_rank_readiness": str(policy.minimum_rank_readiness),
        "required_buy_factors": list(policy.required_buy_factors[market]),
        "holdings_stale_after_days": policy.holdings_stale_after_days,
        "rules": {
            side: {
                name: {"direction": rule.direction, "weight": str(rule.weight)}
                for name, rule in rules.items()
            }
            for side, rules in policy.factors.items()
        },
        **{
            side: [
                {**_candidate(row, side), **(holdings if side == "sell" else {})}
                for row in rank_candidates(
                    universe[side],
                    cutoff,
                    rules,
                    applicable=rules.keys() - inapplicable,
                    minimum_readiness=policy.minimum_rank_readiness,
                    required_factors=policy.required_buy_factors[market]
                    if side == "buy"
                    else (),
                )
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
            **run_context(market, cutoff),
            "cutoff_at": cutoff,
            "payload": {
                **build_payload(universe, cutoff, market, policy, coverage),
                "coverage": dict(coverage),
            },
        },
    )
    return run_id


async def read_run(
    db: AsyncSession, market: Market | None, run_id: UUID | None = None
) -> dict[str, Any] | None:
    if market is None and run_id is None:
        raise ValueError("market or run_id is required")
    base = """
        SELECT id, market, venue, session, cutoff_at, stored_at, payload
        FROM review.candidate_scoring_runs
        WHERE (CAST(:market AS text) IS NULL OR market = :market)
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
        "venue": row["venue"],
        "session": row["session"],
        "as_of": row["cutoff_at"].isoformat(),
        "cutoff_at": row["cutoff_at"].isoformat(),
        "stored_at": row["stored_at"].isoformat(),
        **row["payload"],
    }


async def list_runs(
    db: AsyncSession, market: Market, limit: int = 100
) -> list[dict[str, Any]]:
    """List recent run metadata for a market without loading board payloads."""
    if not 1 <= limit <= 100:
        raise ValueError("limit must be in [1, 100]")
    rows = (
        (
            await db.execute(
                text("""
                SELECT id, market, venue, session, cutoff_at, stored_at,
                       payload->>'policy_version' AS policy_version
                FROM review.candidate_scoring_runs
                WHERE market = :market
                ORDER BY cutoff_at DESC, stored_at DESC, id DESC
                LIMIT :limit
            """),
                {"market": market, "limit": limit},
            )
        )
        .mappings()
        .all()
    )
    return [
        {
            "run_id": str(row["id"]),
            "market": row["market"],
            "venue": row["venue"],
            "session": row["session"],
            "cutoff_at": row["cutoff_at"].isoformat(),
            "stored_at": row["stored_at"].isoformat(),
            "policy_version": row["policy_version"],
        }
        for row in rows
    ]


def top_candidates(run: dict[str, Any], limit: int) -> dict[str, Any]:
    if not 1 <= limit <= 100:
        raise ValueError("limit must be in [1, 100]")
    return {
        **run,
        "buy": run["buy"][:limit],
        "sell": run["sell"][:limit],
    }


async def read_run_page(
    db: AsyncSession, market: Market, limit: int, offset: int
) -> dict[str, Any]:
    """Count saved rows on each board without transferring their payloads."""
    rows = (
        (
            await db.execute(
                text("""
                SELECT id AS run_id, market, venue, session, cutoff_at, stored_at,
                       payload->>'policy_version' AS policy_version,
                       jsonb_array_length(payload->'buy') AS buy_count,
                       jsonb_array_length(payload->'sell') AS sell_count
                FROM review.candidate_scoring_runs
                WHERE market = :market
                ORDER BY cutoff_at DESC, stored_at DESC, id DESC
                LIMIT :limit OFFSET :offset
            """),
                {"market": market, "limit": limit + 1, "offset": offset},
            )
        )
        .mappings()
        .all()
    )
    return {
        "runs": [
            {
                **{
                    key: row[key]
                    for key in (
                        "run_id",
                        "market",
                        "venue",
                        "session",
                        "cutoff_at",
                        "stored_at",
                        "policy_version",
                    )
                },
                "board_counts": {"buy": row["buy_count"], "sell": row["sell_count"]},
            }
            for row in rows[:limit]
        ],
        "next_offset": offset + limit if len(rows) > limit else None,
    }
