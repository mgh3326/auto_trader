"""hk 8354 — the optional registry read never aborts the caller's transaction.

``build_all`` reuses one session across markets: the US registry read and the KR
reads after it. The read runs inside a SAVEPOINT, so an absent view (a SQL error)
leaves the caller's transaction usable and the plans fall back to mock. The real
PostgreSQL behaviour runs in CI; this file drives the same code with a session
stand-in whose failed statement would poison every later one.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.services.level_plans import readers

pytestmark = pytest.mark.unit


class _Poisoned(Exception):
    """The transaction is aborted: every later statement fails."""


class FakeSession:
    """One session: a statement that raises poisons it until a savepoint rolls back."""

    def __init__(self, *, fail: bool) -> None:
        self.fail = fail
        self.poisoned = False
        self.statements: list[str] = []
        self.savepoints_rolled_back = 0

    def begin_nested(self):
        session = self

        class _Savepoint:
            async def __aenter__(self):
                session.statements.append("SAVEPOINT")
                return self

            async def __aexit__(self, exc_type, exc, tb):
                if exc_type is not None:
                    session.poisoned = False
                    session.savepoints_rolled_back += 1
                    session.statements.append("ROLLBACK TO SAVEPOINT")
                return False

        return _Savepoint()

    async def execute(self, statement, params):  # noqa: ANN001, ANN201
        if self.poisoned:
            raise _Poisoned("transaction is aborted")
        if self.fail:
            self.poisoned = True
            raise RuntimeError(
                "relation public.strategy_registry_current does not exist"
            )

        class _Result:
            def all(self):
                return [SimpleNamespace(strategy_id="level_plan.level-plan-v2-rule-1")]

        return _Result()


@pytest.mark.asyncio
async def test_a_missing_registry_view_returns_empty_and_keeps_the_session_usable():
    db = FakeSession(fail=True)
    assert await readers.live_strategy_ids(db, "us") == frozenset()
    assert db.savepoints_rolled_back == 1
    # The next statement on the same session still works — build_all's KR reads.
    db.fail = False
    assert "ROLLBACK TO SAVEPOINT" in db.statements


@pytest.mark.asyncio
async def test_a_readable_registry_returns_the_live_ids():
    db = FakeSession(fail=False)
    assert await readers.live_strategy_ids(db, "us") == frozenset(
        {"level_plan.level-plan-v2-rule-1"}
    )
    assert db.savepoints_rolled_back == 0
