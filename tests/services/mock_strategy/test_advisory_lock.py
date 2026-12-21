"""``SessionAdvisoryLock`` keeps the account lock off ``idle in transaction``.

The account lock is held for a whole pass of market-data, broker and journal
I/O. A transaction-scoped ``pg_try_advisory_xact_lock`` would leave that
backend ``idle in transaction`` the entire time, so a server
``idle_in_transaction_session_timeout`` shorter than the pass would kill it and
release the lock silently while the coroutine kept mutating the account. The
session-level form is committed the moment it is read: the lock survives the
commit, the backend goes ``idle``, and only an explicit unlock or a dead
backend releases it.
"""

from __future__ import annotations

import pytest

from app.core import db
from app.services.mock_strategy.advisory_lock import SessionAdvisoryLock


class _Result:
    def __init__(self, value):
        self._value = value

    def scalar_one(self):
        return self._value


class FakeConnection:
    """Records the SQL and lifecycle calls one lock attempt makes."""

    def __init__(self, *, acquired=True, unlock_returns=True, fail_at=None):
        self.acquired = acquired
        self.unlock_returns = unlock_returns
        self.fail_at = fail_at
        self.statements: list[str] = []
        self.commits = 0
        self.closed = False
        self.invalidated = False

    async def execute(self, statement, params=None):
        sql = str(statement)
        self.statements.append(sql)
        if self.fail_at == "execute":
            raise RuntimeError("connection lost")
        if "pg_try_advisory_lock" in sql:
            return _Result(self.acquired)
        if "pg_advisory_unlock" in sql:
            return _Result(self.unlock_returns)
        return _Result(True)

    async def commit(self):
        if self.fail_at == "commit":
            raise RuntimeError("commit lost")
        self.commits += 1

    async def close(self):
        self.closed = True

    async def invalidate(self):
        self.invalidated = True


def _engine_returning(connection):
    class _Engine:
        async def connect(self):
            return connection

    return _Engine()


@pytest.mark.asyncio
async def test_try_acquire_uses_session_lock_and_commits_immediately(monkeypatch):
    connection = FakeConnection(acquired=True)
    monkeypatch.setattr(db, "engine", _engine_returning(connection), raising=True)

    lock = SessionAdvisoryLock()
    assert await lock.try_acquire(12345) is True

    # Session-level, not transaction-level, and committed so the backend is
    # ``idle`` — not ``idle in transaction`` — while the lock stays held.
    assert "pg_try_advisory_lock" in connection.statements[0]
    assert "xact" not in connection.statements[0]
    assert connection.commits == 1
    assert connection.closed is False
    assert connection.invalidated is False

    await lock.release(12345)
    assert "pg_advisory_unlock" in connection.statements[-1]
    assert connection.commits == 2
    assert connection.closed is True
    assert connection.invalidated is False


@pytest.mark.asyncio
async def test_busy_account_closes_the_connection_and_returns_false(monkeypatch):
    connection = FakeConnection(acquired=False)
    monkeypatch.setattr(db, "engine", _engine_returning(connection), raising=True)

    lock = SessionAdvisoryLock()
    assert await lock.try_acquire(12345) is False
    assert connection.closed is True
    assert connection.invalidated is False
    assert connection.commits == 0


@pytest.mark.asyncio
async def test_unproven_unlock_invalidates_the_backend(monkeypatch):
    connection = FakeConnection(acquired=True, unlock_returns=False)
    monkeypatch.setattr(db, "engine", _engine_returning(connection), raising=True)

    lock = SessionAdvisoryLock()
    assert await lock.try_acquire(12345) is True
    await lock.release(12345)
    # The unlock reported "not held", so the backend cannot be trusted: drop it
    # rather than pool a connection that may still carry the lock.
    assert connection.invalidated is True
    assert connection.closed is False


@pytest.mark.asyncio
async def test_ambiguous_acquire_invalidates_rather_than_pool(monkeypatch):
    connection = FakeConnection(acquired=True, fail_at="commit")
    monkeypatch.setattr(db, "engine", _engine_returning(connection), raising=True)

    lock = SessionAdvisoryLock()
    with pytest.raises(RuntimeError, match="commit lost"):
        await lock.try_acquire(12345)
    assert connection.invalidated is True
