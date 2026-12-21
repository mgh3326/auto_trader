"""The shared paper/demo intent contract needs no database or broker."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.models.mock_strategy import VENUES
from app.services.mock_strategy.recorder import (
    AccountBusy,
    MockStrategyRecorder,
    OrderIntent,
)


def intent(**overrides):
    values = {
        "strategy_id": "fixture.v1",
        "venue": "alpaca_paper",
        "account_ref": "fixture",
        "episode_id": "episode",
        "symbol": "AAPL",
        "side": "buy",
        "qty": None,
        "notional": Decimal("10000"),
        "client_order_id": "fixture-entry",
        "exit_due_at": datetime(2026, 11, 9, 14, 30, tzinfo=UTC),
        "meta": {},
    }
    return OrderIntent(**(values | overrides))


@pytest.mark.parametrize("venue", VENUES)
def test_all_four_mock_venues_and_large_paper_sizes(venue):
    assert intent(venue=venue, notional=Decimal("100000000")).venue == venue


@pytest.mark.parametrize(
    "changes",
    [
        {"venue": "alpaca_live"},
        {"side": "liquidate"},
        {"strategy_id": " "},
        {"qty": None, "notional": None},
        {"notional": Decimal("NaN")},
        {"notional": Decimal("Infinity")},
        {"qty": Decimal("-1")},
        {"exit_due_at": datetime(2026, 11, 9)},
    ],
)
def test_invalid_boundary(changes):
    with pytest.raises(ValueError):
        replace(intent(), **changes)


@pytest.mark.asyncio
async def test_recorder_keeps_first_open_timestamp_with_fake_session():
    row = SimpleNamespace(
        status="accepted", broker_order_id=None, opened_at=None, meta={}
    )

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def begin(self):
            return self

        async def scalars(self, statement):
            return SimpleNamespace(one=lambda: row)

        async def flush(self):
            pass

        def expunge(self, value):
            assert value is row

    recorder = MockStrategyRecorder(session_factory=Session)
    first_open = datetime(2026, 11, 9, 14, 30, tzinfo=UTC)
    await recorder.update("fixture-entry", status="filled", opened_at=first_open)
    refreshed = await recorder.update(
        "fixture-entry", status="filled", opened_at=first_open + timedelta(days=1)
    )
    assert refreshed.opened_at == first_open


class ExpiringSession:
    """Fake SQL results, real SQLAlchemy commit/expiration/detachment semantics."""

    def __init__(self, expire):
        from sqlalchemy.orm import Session

        self.orm = Session(expire_on_commit=expire)
        self.rows = {}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        self.orm.close()

    @asynccontextmanager
    async def begin(self):
        with self.orm.begin():
            yield

    async def execute(self, statement):
        from sqlalchemy.orm import make_transient_to_detached

        from app.models.mock_strategy import MockStrategyOrder

        values = statement.compile().params
        coid = values["client_order_id"]
        if coid not in self.rows:
            fields = {
                column.name: None for column in MockStrategyOrder.__table__.columns
            }
            row = MockStrategyOrder(**(fields | values | {"id": len(self.rows) + 1}))
            make_transient_to_detached(row)
            self.orm.add(row)  # persistent and clean; commit needs no database
            self.rows[coid] = row

    async def scalars(self, statement):
        from types import SimpleNamespace

        coid = statement.compile().params["client_order_id_1"]
        return SimpleNamespace(one=lambda: self.rows[coid])

    def expunge(self, row):
        self.orm.expunge(row)


@pytest.mark.asyncio
@pytest.mark.parametrize("expire", [False, True])
async def test_record_many_returns_loaded_rows_after_real_orm_commit(expire):
    from sqlalchemy import inspect

    from app.services.mock_strategy.recorder import MockStrategyRecorder

    recorder = MockStrategyRecorder(lambda: ExpiringSession(expire))
    values = [intent(), intent(client_order_id="fixture-second", symbol="NVDA")]
    rows = await recorder.record_many(values)
    assert [row.client_order_id for row in rows] == [i.client_order_id for i in values]
    assert [row.symbol for row in rows] == ["AAPL", "NVDA"]
    assert all(row.notional == Decimal("10000") and row.meta == {} for row in rows)
    assert all(
        inspect(row).detached and not inspect(row).expired_attributes for row in rows
    )


class LockState:
    """Advisory-lock state shared across the per-attempt JobAdvisoryLocks."""

    def __init__(self, *, busy_attempts: int = 0):
        self.held: set[int] = set()
        self.busy_attempts = busy_attempts
        self.attempts = 0
        self.releases = 0


class FakeJobLock:
    """One acquire attempt's ``JobAdvisoryLock``."""

    def __init__(self, state: LockState):
        self.state = state
        self.acquired_key: int | None = None

    async def try_acquire(self, key: int) -> bool:
        self.state.attempts += 1
        if self.state.busy_attempts:
            self.state.busy_attempts -= 1
            return False
        if key in self.state.held:
            return False
        self.state.held.add(key)
        self.acquired_key = key
        return True

    async def release(self, key: int) -> None:
        if self.acquired_key is not None:
            self.state.held.discard(self.acquired_key)
            self.state.releases += 1
            self.acquired_key = None


def _recorder(state: LockState, locks: list | None = None):
    def factory():
        lock = FakeJobLock(state)
        if locks is not None:
            locks.append(lock)
        return lock

    return MockStrategyRecorder(lambda: None, lock_factory=factory)


@pytest.mark.asyncio
async def test_account_lock_excludes_other_callers_and_releases_on_exit():
    state = LockState()
    recorder = _recorder(state)
    async with recorder.account_lock(venue="alpaca_paper", account_ref="fixture"):
        with pytest.raises(ValueError, match="already in use"):
            async with recorder.account_lock(
                venue="alpaca_paper", account_ref="fixture"
            ):
                pytest.fail("same account lock was acquired twice")
        assert state.held
    assert not state.held
    assert state.releases == 1


@pytest.mark.asyncio
async def test_account_lock_cancellation_releases_the_session_lock():
    state = LockState()
    recorder = _recorder(state)
    stop = asyncio.CancelledError("fixture cancellation")
    with pytest.raises(asyncio.CancelledError) as caught:
        async with recorder.account_lock(venue="alpaca_paper", account_ref="fixture"):
            raise stop
    assert caught.value is stop and not state.held
    assert state.releases == 1
    async with recorder.account_lock(venue="alpaca_paper", account_ref="fixture"):
        assert state.held
    assert not state.held


@pytest.mark.asyncio
async def test_account_lock_wait_retries_busy_account_then_runs():
    state = LockState(busy_attempts=3)
    locks = []
    recorder = _recorder(state, locks)
    async with recorder.account_lock(
        venue="binance_spot_demo", account_ref="fixture", wait_seconds=5.0
    ):
        assert state.held
    assert state.attempts == 4
    assert len(locks) == state.attempts  # a fresh lock per attempt
    assert not state.held
    assert state.releases == 1


@pytest.mark.asyncio
async def test_account_lock_wait_gives_up_as_account_busy():
    state = LockState(busy_attempts=10**9)
    recorder = _recorder(state)
    with pytest.raises(AccountBusy, match="account busy"):
        async with recorder.account_lock(
            venue="binance_spot_demo", account_ref="fixture", wait_seconds=0.2
        ):
            pytest.fail("account lock acquired while the account stayed busy")
    assert state.attempts > 1
    assert not state.held
    assert state.releases == 0


@pytest.mark.asyncio
async def test_account_lock_default_stays_one_shot():
    state = LockState(busy_attempts=10**9)
    recorder = _recorder(state)
    with pytest.raises(ValueError, match="already in use"):
        async with recorder.account_lock(
            venue="binance_spot_demo", account_ref="fixture"
        ):
            pytest.fail("one-shot account lock acquired while busy")
    assert state.attempts == 1
