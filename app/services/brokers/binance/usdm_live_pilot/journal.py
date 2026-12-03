"""Postgres claim and evidence writes for the isolated live pilot."""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine

from app.services.brokers.binance.usdm_live_pilot.config import P4_EVENTS_TABLE


class Journal:
    def __init__(
        self, connection: AsyncConnection, fingerprint: str, backend_pid: int
    ) -> None:
        self.connection = connection
        self.fingerprint = fingerprint
        self.backend_pid = backend_pid

    async def events(self) -> dict[str, dict[str, Any]]:
        result = await self.connection.execute(
            text(
                f"SELECT event_key, details FROM {P4_EVENTS_TABLE} "
                "WHERE fingerprint = :account"
            ),
            {"account": self.fingerprint},
        )
        return dict(result.tuples().all())

    async def append(self, key: str, kind: str, details: dict[str, Any]) -> bool:
        if kind == "claim" and details.get("exit") is False:
            from app.services.pilot_safety.kill_store import entry_blocked_at_fence

            if await entry_blocked_at_fence(self.connection):
                await self.connection.rollback()
                return False
        result = await self.connection.execute(
            text(
                f"INSERT INTO {P4_EVENTS_TABLE} "
                "(fingerprint, event_key, kind, details) "
                "SELECT :account, :key, :kind, CAST(:details AS jsonb) "
                "WHERE pg_backend_pid() = :backend_pid "
                "ON CONFLICT DO NOTHING RETURNING event_key"
            ),
            {
                "account": self.fingerprint,
                "backend_pid": self.backend_pid,
                "key": key,
                "kind": kind,
                "details": json.dumps(details),
            },
        )
        inserted = result.scalar_one_or_none() is not None
        await self.connection.commit()
        return inserted

    async def check(self) -> None:
        if self.connection.invalidated:
            raise RuntimeError("journal_lease_lost")
        backend_pid = await self.connection.scalar(text("SELECT pg_backend_pid()"))
        if backend_pid != self.backend_pid:
            raise RuntimeError("journal_lease_lost")
        await self.connection.commit()


@asynccontextmanager
async def open_journal(database_url: str, fingerprint: str) -> AsyncGenerator[Journal]:
    from sqlalchemy.pool import NullPool

    engine = create_async_engine(database_url, poolclass=NullPool, hide_parameters=True)
    try:
        async with engine.connect() as connection:
            acquired = await connection.scalar(
                text(
                    "SELECT pg_try_advisory_lock(hashtextextended('binance-usdm-live-pilot', 0))"
                )
            )
            if not acquired:
                raise RuntimeError("journal_busy")
            backend_pid = await connection.scalar(text("SELECT pg_backend_pid()"))
            if type(backend_pid) is not int:
                raise RuntimeError("journal_lease_lost")
            await connection.commit()
            yield Journal(connection, fingerprint, backend_pid)
    finally:
        await engine.dispose()
