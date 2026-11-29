"""hk 7360: the only writer of the US premarket forward tables.

Both tables are insert-only (UPDATE, DELETE and TRUNCATE are refused by trigger
for every role, see the migration). The statements below use ``ON CONFLICT DO
NOTHING`` on the stable keys, so re-running a decision slot or a label pass
returns zero new rows and never changes a stored value. The caller owns the
transaction; this module never commits.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_SIGNAL_INSERT = text(
    """
    INSERT INTO research.us_premarket_forward_signals
        (signal_id, strategy_version, rule_sha256, session_date, decision_slot,
         decision_at, session_segment, arm, symbol, score_pct, score_source,
         score_observed_at, threshold_pct, entered, decision_reason,
         usable_event_count, event_refs, event_exclusions, candidate_sources,
         entry_venue, entry_bar_at, entry_price, entry_reason)
    VALUES
        (:signal_id, :strategy_version, :rule_sha256, :session_date, :decision_slot,
         :decision_at, :session_segment, :arm, :symbol, :score_pct, :score_source,
         :score_observed_at, :threshold_pct, :entered, :decision_reason,
         :usable_event_count, CAST(:event_refs AS jsonb),
         CAST(:event_exclusions AS jsonb), :candidate_sources, :entry_venue,
         :entry_bar_at, :entry_price, :entry_reason)
    ON CONFLICT (signal_id) DO NOTHING
    """
)

_LABEL_INSERT = text(
    """
    INSERT INTO research.us_premarket_forward_labels
        (signal_id, horizon, status, reason, exit_bar_at, exit_price, return_rate)
    VALUES
        (:signal_id, :horizon, :status, :reason, :exit_bar_at, :exit_price,
         :return_rate)
    ON CONFLICT (signal_id, horizon) DO NOTHING
    """
)


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, default=_json_default)


def _json_default(value: object) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    raise TypeError(f"not JSON serializable: {type(value).__name__}")


async def insert_signals(
    session: AsyncSession, rows: Sequence[Mapping[str, Any]]
) -> int:
    """Insert signal rows; return how many were new (the rest already existed)."""
    created = 0
    for row in rows:
        params = dict(row)
        params["event_refs"] = _json(params["event_refs"])
        params["event_exclusions"] = _json(params["event_exclusions"])
        result = await session.execute(_SIGNAL_INSERT, params)
        created += int(result.rowcount or 0)
    return created


async def insert_labels(
    session: AsyncSession, rows: Sequence[Mapping[str, Any]]
) -> int:
    created = 0
    for row in rows:
        result = await session.execute(_LABEL_INSERT, dict(row))
        created += int(result.rowcount or 0)
    return created


def signal_row(
    *,
    signal: UUID,
    strategy_version: str,
    rule_sha256: str,
    session_date: Any,
    decision_slot: str,
    decision_at: datetime,
    session_segment: str,
    arm: str,
    symbol: str,
    score_pct: Decimal | None,
    score_source: str | None,
    score_observed_at: datetime | None,
    threshold_pct: Decimal,
    entered: bool,
    decision_reason: str,
    event_refs: list[dict[str, Any]],
    event_exclusions: dict[str, int],
    candidate_sources: list[str],
    entry_venue: str | None,
    entry_bar_at: datetime | None,
    entry_price: Decimal | None,
    entry_reason: str,
) -> dict[str, Any]:
    """The parameter dict for one signal insert (checked by the DB CHECKs too)."""
    return {
        "signal_id": signal,
        "strategy_version": strategy_version,
        "rule_sha256": rule_sha256,
        "session_date": session_date,
        "decision_slot": decision_slot,
        "decision_at": decision_at,
        "session_segment": session_segment,
        "arm": arm,
        "symbol": symbol,
        "score_pct": score_pct,
        "score_source": score_source,
        "score_observed_at": score_observed_at,
        "threshold_pct": threshold_pct,
        "entered": entered,
        "decision_reason": decision_reason,
        "usable_event_count": len(event_refs),
        "event_refs": event_refs,
        "event_exclusions": event_exclusions,
        "candidate_sources": candidate_sources,
        "entry_venue": entry_venue,
        "entry_bar_at": entry_bar_at,
        "entry_price": entry_price,
        "entry_reason": entry_reason,
    }
