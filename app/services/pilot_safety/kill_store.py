"""Shared kill ledger ``review.pilot_global_kill_events`` (hk 7441).

Append-only table (DB trigger refuses UPDATE/DELETE/TRUNCATE). The newest
event is the state: ``global_kill`` kills every pilot's new entries, an
``operator_resume`` row lifts it. Resume exists only here — via
``scripts/pilot_global_kill.py resume --confirm`` — nowhere else.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from sqlalchemy import text

TABLE = "review.pilot_global_kill_events"


async def global_kill_state(session) -> dict[str, Any]:
    """``{"killed": bool, "since": datetime|None}`` from the newest event."""
    row = (
        await session.execute(
            text(f"SELECT kind, at FROM {TABLE} ORDER BY seq DESC LIMIT 1")
        )
    ).first()
    if row is None or row[0] != "global_kill":
        return {"killed": False, "since": None}
    since = row[1]
    return {"killed": True, "since": since if isinstance(since, datetime) else None}


async def persist_kill(
    session, *, pilot: str, details: dict[str, Any], commit: bool = True
) -> bool:
    """Append a kill unless already killed. A lock owner can commit on context exit."""
    if (await global_kill_state(session))["killed"]:
        return False
    await session.execute(
        text(
            f"INSERT INTO {TABLE} (kind, pilot, details) "
            "VALUES ('global_kill', :pilot, CAST(:details AS jsonb))"
        ),
        {"pilot": pilot, "details": json.dumps(details, allow_nan=False, default=str)},
    )
    if commit:
        await session.commit()
    return True


async def resume(session, *, operator: str, reason: str) -> None:
    """Append ``operator_resume`` — the only way back. Commits."""
    await session.execute(
        text(
            f"INSERT INTO {TABLE} (kind, pilot, details) "
            "VALUES ('operator_resume', 'operator', CAST(:details AS jsonb))"
        ),
        {
            "details": json.dumps(
                {"operator": operator, "reason": reason}, allow_nan=False
            ),
        },
    )
    await session.commit()
