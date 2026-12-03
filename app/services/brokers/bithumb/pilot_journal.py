"""Persistent P5 claims and observations under a single pilot writer lock."""

import json
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Any
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from .pilot_policy import PilotRejected

_LOCK = 7392_01


class PilotJournal:
    def __init__(self, connection: AsyncConnection) -> None:
        self._connection = connection

    @property
    def session(self) -> AsyncConnection:
        """The locked writer connection, for same-transaction safety checks."""
        return self._connection

    async def append(
        self, kind: str, claim: str | None, details: dict[str, Any]
    ) -> None:
        if kind == "claim" and details.get("side") == "bid":
            from app.services.pilot_safety.kill_store import entry_blocked_at_fence

            if await entry_blocked_at_fence(self._connection):
                await self._connection.rollback()
                raise PilotRejected("global_loss_kill")
        await self._connection.execute(
            text("""
                INSERT INTO review.bithumb_pilot_events (event_id, claim_id, kind, details)
                VALUES (CAST(:event_id AS uuid), CAST(:claim AS uuid), :kind, CAST(:details AS jsonb))
            """),
            {
                "event_id": str(uuid4()),
                "claim": claim,
                "kind": kind,
                "details": json.dumps(details),
            },
        )
        await self._connection.commit()

    async def events(self) -> list[Mapping[str, Any]]:
        result = await self._connection.execute(
            text("""
            SELECT claim_id::text AS claim, kind, details, recorded_at
              FROM review.bithumb_pilot_events
             ORDER BY recorded_at, event_id
        """)
        )
        events = [dict(row) for row in result.mappings()]
        await self._connection.commit()
        return events


@asynccontextmanager
async def locked_journal(engine: AsyncEngine) -> AsyncIterator[PilotJournal]:
    async with engine.connect() as connection:
        acquired = await connection.scalar(
            text("SELECT pg_try_advisory_lock(:key)"), {"key": _LOCK}
        )
        if acquired is not True:
            raise PilotRejected("pilot_busy")
        try:
            await connection.commit()
            yield PilotJournal(connection)
        finally:
            try:
                await connection.rollback()
                await connection.execute(
                    text("SELECT pg_advisory_unlock(:key)"), {"key": _LOCK}
                )
                await connection.commit()
            except BaseException:
                await connection.invalidate()
                raise
