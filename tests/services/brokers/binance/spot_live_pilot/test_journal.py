"""Local journal boundary checks with a non-network fake connection."""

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
async def test_global_lock_spans_dispatch_commit(monkeypatch):
    connection = Connection([None, 1, None])
    store = journal.Journal(connection, "a" * 64, 101)

    async def not_killed(_connection):
        return {"killed": False}

    monkeypatch.setattr(journal, "read_global_kill_state", not_killed)
    async with store.global_entry_lock() as killed:
        assert killed is False
        assert await store.dispatch(order().key)
    operations = connection.operations
    lock = next(
        i
        for i, op in enumerate(operations)
        if op[0] == "execute" and "pg_advisory_lock(" in op[1]
    )
    dispatch_commit = next(i for i, op in enumerate(operations) if op[0] == "commit")
    unlock = next(
        i
        for i, op in enumerate(operations)
        if op[0] == "execute" and "pg_advisory_unlock(" in op[1]
    )
    assert lock < dispatch_commit < unlock


@pytest.mark.asyncio
async def test_global_loss_adapter_uses_full_shared_check_without_extra_hosts(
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
    assert calls == [
        (connection, {"pilot": "p7", "usd_krw": None, "allow_external_evidence": False})
    ]
    assert await store.global_entry_blocked() is True


@pytest.mark.asyncio
async def test_invalid_fill_rolls_back_without_recording_observation():
    connection = Connection()
    store = journal.Journal(connection, "a" * 64, 101)
    with pytest.raises(ValueError, match="trade_id_invalid"):
        await store.record_evidence(order().key, "BTCUSDT", {}, [{"trade_id": "bad"}])
    assert connection.operations[-1] == ("rollback",)
    assert not any(op[0] == "execute" for op in connection.operations)
