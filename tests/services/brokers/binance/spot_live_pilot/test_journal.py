"""Local journal boundary checks with a non-network fake connection."""

from contextlib import asynccontextmanager
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.services.brokers.binance.spot_live_pilot import journal


class Result:
    def __init__(self, value):
        self.value = value

    def scalar_one_or_none(self):
        return self.value


class Connection:
    invalidated = False

    def __init__(self, values=()):
        self.values = iter(values)
        self.operations = []
        self.pid = 101

    async def scalar(self, statement, *args):
        self.operations.append(("scalar", str(statement)))
        return self.pid

    async def execute(self, statement, params=None):
        self.operations.append(("execute", str(statement), params))
        return Result(next(self.values))

    async def commit(self):
        self.operations.append(("commit",))

    async def rollback(self):
        self.operations.append(("rollback",))


def order(request_id="request-1"):
    return journal.OrderClaim(
        request_id=request_id,
        symbol="BTCUSDT",
        side="BUY",
        origin="board",
        time_in_force="GTC",
        price=Decimal("100"),
        quantity=Decimal("1"),
        rationale="a written rationale",
        line_ref=None,
        details={},
    )


def test_claim_keys_are_deterministic_and_fit_binance():
    key = journal.claim_key("request-1")
    assert key == journal.claim_key("request-1")
    assert len(key) <= 36
    assert key != journal.claim_key("request-1", cancel=True)
    assert key != journal.claim_key("request-2")
    for invalid in ("", "spaces are not keys", "x" * 65):
        with pytest.raises(ValueError, match="request_id_invalid"):
            journal.claim_key(invalid)


@pytest.mark.asyncio
async def test_claim_and_dispatch_commit_before_returning():
    connection = Connection([1, 2, None])
    store = journal.Journal(connection, "a" * 64, 101)
    assert await store.claim_order(order()) is True
    assert connection.operations[-1] == ("commit",)
    assert await store.dispatch(order().key) is True
    assert connection.operations[-1] == ("commit",)
    assert await store.dispatch(order().key) is False
    assert connection.operations[-1] == ("commit",)


@pytest.mark.asyncio
async def test_lost_backend_refuses_before_insert():
    connection = Connection()
    store = journal.Journal(connection, "a" * 64, 101)
    connection.pid = 102
    with pytest.raises(RuntimeError, match="journal_lease_lost"):
        await store.claim_order(order())
    assert not any(op[0] == "execute" for op in connection.operations)


@pytest.mark.asyncio
async def test_unknown_pilot_kill_state_fails_closed():
    connection = Connection()
    store = journal.Journal(connection, "a" * 64, 101)
    with pytest.raises(RuntimeError, match="pilot_kill_unknown"):
        await store.killed()


@pytest.mark.asyncio
async def test_short_kill_and_global_fence_ends_at_dispatch_commit(monkeypatch):
    from app.services.pilot_safety import kill_store

    connection = Connection([None, 1])
    store = journal.Journal(connection, "a" * 64, 101)

    async def not_blocked(_connection):
        return False

    async def not_killed():
        return False

    monkeypatch.setattr(kill_store, "entry_blocked_at_fence", not_blocked)
    monkeypatch.setattr(store, "killed", not_killed)
    async with store.entry_fence(buy=True):
        assert await store.dispatch(order().key)
    operations = connection.operations
    lock = next(
        i
        for i, op in enumerate(operations)
        if op[0] == "execute" and "pg_advisory_xact_lock(" in op[1]
    )
    dispatch_commit = next(i for i, op in enumerate(operations) if op[0] == "commit")
    assert lock < dispatch_commit
    assert not any(
        op[0] == "execute" and "pg_advisory_lock(" in op[1] for op in operations
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("pending,expected", [(False, "kill"), (True, "kill_pending")])
async def test_kill_uses_short_p7_transaction_fence(pending, expected):
    connection = Connection([None, pending, 1])
    store = journal.Journal(connection, "a" * 64, 101)
    assert await store.kill("p7k-test", "stop") == expected
    statements = [op[1] for op in connection.operations if op[0] == "execute"]
    assert (
        "binance-spot-p7-kill" in statements[0]
        and "SELECT EXISTS" in statements[1]
        and "INSERT INTO" in statements[2]
        and all("7441001" not in sql for sql in statements)
    )
    assert connection.operations[-1] == ("commit",)


@pytest.mark.asyncio
async def test_unleased_connection_does_not_acquire_writer_lease(monkeypatch):
    connection = Connection()
    options = {}

    class Engine:
        @asynccontextmanager
        async def connect(self):
            yield connection

        async def dispose(self):
            pass

    def create_engine(*_args, **kwargs):
        options.update(kwargs)
        return Engine()

    monkeypatch.setattr(journal, "create_async_engine", create_engine)
    async with journal.open_journal("unused", "a" * 64, lease=False) as store:
        assert store.connection is connection
    assert options["isolation_level"] == "READ COMMITTED"
    assert not any(
        op[0] == "scalar" and "pg_try_advisory_lock" in op[1]
        for op in connection.operations
    )


@pytest.mark.asyncio
async def test_global_loss_adapter_uses_standard_shared_check_without_p7_key(
    monkeypatch,
):
    from app.services.pilot_safety import check, kill_store

    connection = Connection()
    store = journal.Journal(connection, "a" * 64, 101)
    calls = []

    async def evaluate(session, **kwargs):
        calls.append((session, kwargs))
        return SimpleNamespace(blocked=False, reason=None)

    async def fence(session):
        assert session is connection
        return True

    monkeypatch.setattr(check, "check_global_kill", evaluate)
    monkeypatch.setattr(kill_store, "entry_blocked_at_fence", fence)
    assert await store.prepare_global_entry() is None
    assert calls == [(connection, {"pilot": "p7", "usd_krw": None})]
    with pytest.raises(journal.FenceRefused, match="global_safety_changed"):
        async with store.entry_fence(buy=True):
            pass
    assert connection.operations[-1] == ("rollback",)


@pytest.mark.asyncio
async def test_invalid_fill_rolls_back_without_recording_observation():
    connection = Connection()
    store = journal.Journal(connection, "a" * 64, 101)
    with pytest.raises(ValueError, match="trade_id_invalid"):
        await store.record_evidence(order().key, "BTCUSDT", {}, [{"trade_id": "bad"}])
    assert connection.operations[-1] == ("rollback",)
    assert not any(op[0] == "execute" for op in connection.operations)
