"""Shared kill ledger ``review.pilot_global_kill_events`` (hk 7441).

Append-only table (DB trigger refuses UPDATE/DELETE/TRUNCATE). The newest
event is the state: ``global_kill`` kills every pilot's new entries, an
``operator_resume`` row lifts it. Resume exists only here — via
``scripts/pilot_global_kill.py resume --confirm`` — nowhere else.
"""

from __future__ import annotations

import json
import re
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


async def read_global_kill_state(session) -> dict[str, Any]:
    """Isolate PostgreSQL read failures from the caller's transaction."""
    savepoint = getattr(session, "begin_nested", None)
    if savepoint is None:
        return await global_kill_state(session)
    async with savepoint():
        return await global_kill_state(session)


async def _lock(session) -> None:
    await session.execute(text("SELECT pg_advisory_xact_lock(7441001)"))


async def entry_blocked_at_fence(session) -> bool:
    """Hold the global lock until the caller commits or rolls back its claim."""
    if session is None:
        return False
    await _lock(session)
    return (await read_global_kill_state(session))["killed"]


async def persist_kill(
    session, *, pilot: str, details: dict[str, Any], commit: bool = True
) -> bool:
    """Append a kill unless already killed. A lock owner can commit on context exit."""
    await _lock(session)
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


async def _append_operator_resume(session, *, actor: str, reason: str) -> None:
    """Append ``operator_resume`` — the only way back. Commits."""
    if not re.fullmatch(r"operator:[A-Za-z0-9][A-Za-z0-9_.@-]{0,127}", actor) or (
        actor.split(":", 1)[1].lower() == "auto_trader-design"
    ):
        raise ValueError("resume requires an operator actor")
    await _lock(session)
    await session.execute(
        text(
            f"INSERT INTO {TABLE} (kind, pilot, details) "
            "VALUES ('operator_resume', 'operator', CAST(:details AS jsonb))"
        ),
        {
            "details": json.dumps({"actor": actor, "reason": reason}, allow_nan=False),
        },
    )
    await session.commit()
