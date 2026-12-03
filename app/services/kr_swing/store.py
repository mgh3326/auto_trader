"""The only writer of the KR swing tables (hk 8231).

``research.kr_swing_signals``, ``research.kr_swing_sessions``,
``research.kr_swing_entries`` and ``research.kr_swing_outcomes`` are insert-only:
UPDATE, DELETE and TRUNCATE are refused by triggers for every role. Every insert
is ``ON CONFLICT DO NOTHING`` on the natural key, so a re-run writes zero rows and
the first stored value is never overwritten.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.kr_swing.rules import OutcomeRow

_INSERT_SIGNAL = text(
    """
    INSERT INTO research.kr_swing_signals (
        rule_version, session_date, symbol, grp, display_only, close,
        conditions, capture_time, capture_source, first_enterable_at,
        universe_basis
    ) VALUES (
        :rule_version, :session_date, :symbol, :grp, :display_only, :close,
        CAST(:conditions AS jsonb), :capture_time, :capture_source,
        :first_enterable_at, :universe_basis
    )
    ON CONFLICT (rule_version, session_date, symbol, grp) DO NOTHING
    """
)

_CLAIM_SESSION = text(
    """
    INSERT INTO research.kr_swing_sessions (rule_version, session_date, group_counts)
    VALUES (:rule_version, :session_date, CAST(:group_counts AS jsonb))
    ON CONFLICT (rule_version, session_date) DO NOTHING
    RETURNING session_date
    """
)

_INSERT_ENTRY = text(
    """
    INSERT INTO research.kr_swing_entries (
        signal_id, fill_status, entry_session, entry_price, evidence_at
    ) VALUES (
        :signal_id, :fill_status, :entry_session, :entry_price, :evidence_at
    )
    ON CONFLICT (signal_id) DO NOTHING
    """
)

_LOAD_ENTRY = text(
    """
    SELECT fill_status, entry_price FROM research.kr_swing_entries
    WHERE signal_id = :signal_id
    """
)

_INSERT_OUTCOME = text(
    """
    INSERT INTO research.kr_swing_outcomes (
        signal_id, kind, horizon, fill_status, entry_session, entry_price,
        exit_session, net_return, mfe, mae, touch_result, touch_session,
        evidence_at
    ) VALUES (
        :signal_id, :kind, :horizon, :fill_status, :entry_session, :entry_price,
        :exit_session, :net_return, :mfe, :mae, :touch_result, :touch_session,
        :evidence_at
    )
    ON CONFLICT (signal_id, kind, horizon) DO NOTHING
    """
)


@dataclass(frozen=True)
class SignalRecord:
    rule_version: str
    session_date: date
    symbol: str
    grp: str
    display_only: bool
    close: Decimal
    conditions: dict[str, object]
    capture_time: datetime
    capture_source: str
    first_enterable_at: datetime
    universe_basis: str


async def insert_signals(session: AsyncSession, records: Sequence[SignalRecord]) -> int:
    """Insert signal rows. Returns the number actually inserted."""
    inserted = 0
    for record in records:
        result = await session.execute(
            _INSERT_SIGNAL,
            {
                "rule_version": record.rule_version,
                "session_date": record.session_date,
                "symbol": record.symbol,
                "grp": record.grp,
                "display_only": record.display_only,
                "close": record.close,
                "conditions": json.dumps(record.conditions, sort_keys=True),
                "capture_time": record.capture_time,
                "capture_source": record.capture_source,
                "first_enterable_at": record.first_enterable_at,
                "universe_basis": record.universe_basis,
            },
        )
        inserted += int(result.rowcount or 0)
    return inserted


async def claim_session(
    session: AsyncSession,
    rule_version: str,
    session_date: date,
    counts: dict[str, int],
) -> bool:
    """Claim one rule and session. True only for the first claim, which then owns the cohort.

    The claim row is written in the same transaction as the cohort, so a
    completed run (including an empty cohort) and any concurrent retry cannot
    both add signal rows for the same session.
    """
    result = await session.execute(
        _CLAIM_SESSION,
        {
            "rule_version": rule_version,
            "session_date": session_date,
            "group_counts": json.dumps(counts, sort_keys=True),
        },
    )
    return result.first() is not None


async def store_entry(
    session: AsyncSession,
    signal_id: int,
    decision: tuple[str, Decimal | None],
    *,
    entry_session: date,
    evidence_at: datetime,
) -> tuple[str, Decimal | None]:
    """Store the next-open decision once and return the stored (winning) decision.

    A concurrent writer that stored first wins; this call then reads and returns
    that decision, so every horizon of the signal uses the same entry.
    """
    fill_status, entry_price = decision
    await session.execute(
        _INSERT_ENTRY,
        {
            "signal_id": signal_id,
            "fill_status": fill_status,
            "entry_session": entry_session if entry_price is not None else None,
            "entry_price": entry_price,
            "evidence_at": evidence_at,
        },
    )
    row = (await session.execute(_LOAD_ENTRY, {"signal_id": signal_id})).one()
    price = None if row.entry_price is None else Decimal(str(row.entry_price))
    return (row.fill_status, price)


async def insert_outcomes(
    session: AsyncSession,
    signal_id: int,
    items: Sequence[tuple[OutcomeRow, datetime]],
) -> int:
    """Insert outcome rows for one signal, each with its evidence timestamp."""
    inserted = 0
    for row, evidence_at in items:
        result = await session.execute(
            _INSERT_OUTCOME,
            {
                "signal_id": signal_id,
                "kind": row.kind,
                "horizon": row.horizon,
                "fill_status": row.fill_status,
                "entry_session": row.entry_session,
                "entry_price": row.entry_price,
                "exit_session": row.exit_session,
                "net_return": row.net_return,
                "mfe": row.mfe,
                "mae": row.mae,
                "touch_result": row.touch_result,
                "touch_session": row.touch_session,
                "evidence_at": evidence_at,
            },
        )
        inserted += int(result.rowcount or 0)
    return inserted
