"""Session-level advisory lock for the mock paper accounts.

``mock_strategy`` is fenced off from the order services, so it cannot import
the hardened ``order_proposals.callback_inbox.locks.PostgresJobAdvisoryLock``.
This is the same mechanism on ``app.core.db``:

* ``session`` scope, not ``xact`` — the lock is committed the moment it is
  read, so the holder is ``idle`` rather than ``idle in transaction`` for the
  whole critical section. ``idle_in_transaction_session_timeout`` would
  otherwise kill that backend mid-pass and release the lock silently while the
  coroutine kept mutating the account.
* a dedicated ``AsyncConnection`` — the lock's lifetime is exactly this object,
  never a pooled ORM session that could check a still-locked backend back in.
* release-or-invalidate — a backend whose unlock cannot be proven is dropped,
  so a possibly-locked connection is never returned to the pool.
"""

from __future__ import annotations

import asyncio
import contextlib

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

_TRY_LOCK = text("SELECT pg_try_advisory_lock(CAST(:key AS bigint))")
_UNLOCK = text("SELECT pg_advisory_unlock(CAST(:key AS bigint))")


class SessionAdvisoryLock:
    """One account-lock attempt on its own backend connection.

    Exposes the ``try_acquire``/``release`` pair ``account_lock`` retries.
    """

    def __init__(self) -> None:
        self._connection: AsyncConnection | None = None

    async def try_acquire(self, key: int) -> bool:
        from app.core import db

        connection = await db.engine.connect()
        try:
            acquired = bool(
                (await connection.execute(_TRY_LOCK, {"key": key})).scalar_one()
            )
            if acquired:
                # Close the transaction, not the lock: a session-level advisory
                # lock survives COMMIT, so the backend stops being ``idle in
                # transaction`` while the lock stays held for the whole body.
                await connection.commit()
        except BaseException:
            # The acquire is ambiguous — the lock may be held. Drop the backend
            # rather than pool a connection that could carry it.
            with contextlib.suppress(Exception):
                await connection.invalidate()
            raise
        if not acquired:
            with contextlib.suppress(Exception):
                await connection.close()
            return False
        self._connection = connection
        return True

    async def release(self, key: int) -> None:
        connection = self._connection
        if connection is None:
            return
        self._connection = None
        released = False
        try:
            released = bool(
                (await connection.execute(_UNLOCK, {"key": key})).scalar_one()
            )
            await connection.commit()
        except BaseException:
            released = False
        if released:
            with contextlib.suppress(Exception):
                await connection.close()
        else:
            # The unlock could not be proven, so the backend may still hold the
            # lock. Shield the discard so a second cancellation cannot leave a
            # possibly-locked connection to be checked back in: invalidate drops
            # the socket, the backend exits, and PostgreSQL releases every
            # advisory lock it held.
            await asyncio.shield(connection.invalidate())
