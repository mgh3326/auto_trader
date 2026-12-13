"""Local journal boundary checks with a non-network fake connection."""

from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.services.brokers.binance.spot_live_pilot import journal


class Result:
    def __init__(self, value):
        self.value = value

    def scalar_one_or_none(self):
        return self.value

    def mappings(self):
        return self

    def all(self):
        return self.value

    def first(self):
        return self.value


class Connection:
    invalidated = False

    def __init__(self, values=(), scalars=()):
        self.values = iter(values)
        self.scalars = iter(scalars)
        self.operations = []
        self.pid = 101

    async def scalar(self, statement, *args):
        self.operations.append(("scalar", str(statement)))
        if "pg_backend_pid" in str(statement):
            return self.pid
        return next(self.scalars, self.pid)

    @asynccontextmanager
    async def begin_nested(self):
        yield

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
    connection = Connection([None, None, 1, 2, None], scalars=[False])
    store = journal.Journal(connection, "a" * 64, 101)
    assert await store.claim_order(order()) is True
    assert connection.operations[-1] == ("commit",)
    assert await store.dispatch(order().key) is True
    assert connection.operations[-1] == ("commit",)
    assert await store.dispatch(order().key) is False
    assert connection.operations[-1] == ("commit",)


@pytest.mark.asyncio
async def test_kill_latch_blocks_direct_claim_before_insert():
    connection = Connection([None, None], scalars=[True])
    store = journal.Journal(connection, "a" * 64, 101)
    with pytest.raises(journal.FenceRefused, match="pilot_killed"):
        await store.claim_order(order())
    statements = [op[1] for op in connection.operations if op[0] == "execute"]
    assert "7441001" in statements[0]
    assert "binance-spot-p7-kill" in statements[1]
    assert all("INSERT" not in statement for statement in statements)
    assert connection.operations[-1] == ("rollback",)


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["BUY", "SELL"])
async def test_bnb_buy_and_sell_claims_are_disabled_before_database(side):
    connection = Connection([1])
    store = journal.Journal(connection, "a" * 64, 101)
    with pytest.raises(journal.FenceRefused, match="bnb_fee_bound_unproven"):
        await store.claim_order(replace(order(), symbol="BNBUSDT", side=side))
    assert not connection.operations


@pytest.mark.asyncio
async def test_lost_backend_refuses_before_insert():
    connection = Connection()
    store = journal.Journal(connection, "a" * 64, 101)
    connection.pid = 102
    with pytest.raises(RuntimeError, match="journal_lease_lost"):
        await store.claim_order(order())
    assert not any(op[0] == "execute" for op in connection.operations)


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["rationale", "line_ref"])
async def test_claim_rejects_nul_before_database(field):
    connection = Connection([1])
    store = journal.Journal(connection, "a" * 64, 101)
    with pytest.raises(ValueError, match="claim_text_invalid"):
        await store.claim_order(replace(order(), **{field: "valid text\x00bad"}))
    assert not connection.operations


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
async def test_buy_dispatch_persists_verified_watermark_plus_own_row(monkeypatch):
    import json

    from app.services.pilot_safety import kill_store

    proof = (1, 2, 3, 4, 5)
    connection = Connection([None, 1], scalars=["BUY"])
    store = journal.Journal(connection, "a" * 64, 101)

    async def not_blocked(_connection):
        return False

    async def not_killed():
        return False

    monkeypatch.setattr(kill_store, "get_entry_proof", lambda: proof)
    monkeypatch.setattr(kill_store, "entry_blocked_at_fence", not_blocked)
    monkeypatch.setattr(store, "killed", not_killed)
    async with store.entry_fence(buy=True):
        assert await store.dispatch_buy_with_watermark(order().key)
        with pytest.raises(journal.FenceRefused, match="global_safety_changed"):
            await store.dispatch_buy_with_watermark(order().key)
    dispatch = next(
        op
        for op in connection.operations
        if op[0] == "execute" and "INSERT INTO" in op[1]
    )
    assert json.loads(dispatch[2]["details"])["shared_watermark_after_dispatch"] == [
        1,
        2,
        3,
        4,
        6,
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["wire", "evidence", "evidence_error", "kill"])
async def test_transaction_end_invalidates_fenced_buy_proof(monkeypatch, operation):
    from app.services.pilot_safety import kill_store

    values = {
        "wire": [None, None, ({}, "SELL")],
        "evidence": [None, None, [], 1],
        "evidence_error": [None],
        "kill": [None, None, [], 1],
    }
    connection = Connection(values[operation])
    store = journal.Journal(connection, "a" * 64, 101)
    killed = False

    async def not_blocked(_connection):
        return False

    async def local_state():
        return killed

    monkeypatch.setattr(kill_store, "get_entry_proof", lambda: (1, 2, 3, 4, 5))
    monkeypatch.setattr(kill_store, "entry_blocked_at_fence", not_blocked)
    monkeypatch.setattr(store, "killed", local_state)
    async with store.entry_fence(buy=True):
        if operation == "wire":
            assert await store.wire_permitted(order().key, buy=False)
        elif operation == "evidence":
            await store.record_evidence(order().key, "BTCUSDT", {}, [])
        elif operation == "evidence_error":
            with pytest.raises(ValueError, match="trade_id_invalid"):
                await store.record_evidence(
                    order().key, "BTCUSDT", {}, [{"trade_id": "invalid"}]
                )
        else:
            assert await store.kill("p7k-test", "stop") == "kill"
        killed = True
        with pytest.raises(journal.FenceRefused, match="global_safety_changed"):
            await store.dispatch_buy_with_watermark(order().key)
    assert not any(
        op[0] == "execute"
        and "INSERT INTO" in op[1]
        and op[2].get("dispatch_kind") == "dispatch"
        for op in connection.operations
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", [None, 0, 1, 2, 3, 4])
async def test_post_dispatch_watermark_change_refuses_fake_wire(monkeypatch, changed):
    from app.services.pilot_safety import kill_store

    expected = [1, 2, 3, 4, 6]
    actual = list(expected)
    if changed is not None:
        actual[changed] += 1
    connection = Connection(
        [None, None, ({"shared_watermark_after_dispatch": expected}, "BUY")]
    )
    store = journal.Journal(connection, "a" * 64, 101)
    sent = []

    async def not_killed():
        return False

    async def global_state(_connection):
        return {"killed": False}

    async def current_watermark(_connection):
        return tuple(actual)

    monkeypatch.setattr(store, "killed", not_killed)
    monkeypatch.setattr(kill_store, "read_global_kill_state", global_state)
    monkeypatch.setattr(kill_store, "journal_watermark", current_watermark)
    if await store.wire_permitted(order().key, buy=True):
        sent.append("fake POST")
    assert bool(sent) is (changed is None)
    assert connection.operations[-1] == ("rollback",)


@pytest.mark.asyncio
async def test_changed_other_pilot_watermark_blocks_post_dispatch_fake_send(
    monkeypatch,
):
    import inspect

    import httpx

    from app.services.pilot_safety import kill_store

    expected = [1, 2, 3, 4, 6]
    connection = Connection(
        [None, None, ({"shared_watermark_after_dispatch": expected}, "BUY")]
    )
    store = journal.Journal(connection, "a" * 64, 101)

    async def not_killed():
        return False

    async def global_state(_connection):
        return {"killed": False}

    async def changed_p5(_connection):
        return (1, 2, 4, 4, 6)

    monkeypatch.setattr(store, "killed", not_killed)
    monkeypatch.setattr(kill_store, "read_global_kill_state", global_state)
    monkeypatch.setattr(kill_store, "journal_watermark", changed_p5)
    # Exercise the same behavior on both the previous and new public signature.
    if "key" in inspect.signature(store.wire_permitted).parameters:
        allowed = await store.wire_permitted(order().key, buy=True)
    else:
        allowed = await store.wire_permitted(buy=True)
    fake_posts = []
    transport = httpx.MockTransport(
        lambda request: (fake_posts.append(request.method), httpx.Response(200))[1]
    )
    try:
        if allowed:
            await transport.handle_async_request(
                httpx.Request("POST", "https://api.binance.com/api/v3/order")
            )
        assert fake_posts == []
    finally:
        await transport.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", ["lease", "local_kill", "global_kill", "missing_proof"]
)
async def test_post_dispatch_fence_rejects_each_independent_failure(
    monkeypatch, failure
):
    from app.services.pilot_safety import kill_store

    details = (
        {}
        if failure == "missing_proof"
        else {"shared_watermark_after_dispatch": [1, 2, 3, 4, 6]}
    )
    connection = Connection([None, None, (details, "BUY")])
    store = journal.Journal(connection, "a" * 64, 101)
    if failure == "lease":
        connection.pid = 102

    async def local_state():
        return failure == "local_kill"

    async def global_state(_connection):
        return {"killed": failure == "global_kill"}

    async def watermark(_connection):
        return (1, 2, 3, 4, 6)

    monkeypatch.setattr(store, "killed", local_state)
    monkeypatch.setattr(kill_store, "read_global_kill_state", global_state)
    monkeypatch.setattr(kill_store, "journal_watermark", watermark)
    if failure == "lease":
        with pytest.raises(RuntimeError, match="journal_lease_lost"):
            await store.wire_permitted(order().key, buy=True)
    else:
        assert not await store.wire_permitted(order().key, buy=True)
    assert connection.operations[-1] == ("rollback",)


@pytest.mark.asyncio
async def test_sell_dispatch_recheck_never_reads_shared_buy_kill(monkeypatch):
    from app.services.pilot_safety import kill_store

    connection = Connection([None, ({}, "SELL")])
    store = journal.Journal(connection, "a" * 64, 101)

    async def local_state():
        return False

    async def forbidden(_connection):
        raise AssertionError("SELL recovery must not use the shared BUY kill")

    monkeypatch.setattr(store, "killed", local_state)
    monkeypatch.setattr(kill_store, "read_global_kill_state", forbidden)
    assert await store.wire_permitted(order().key, buy=False)
    assert all(
        "7441001" not in op[1] for op in connection.operations if op[0] == "execute"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("pending,expected", [(False, "kill"), (True, "kill_pending")])
async def test_kill_uses_short_p7_transaction_fence(pending, expected):
    events = [{"id": 1, "event_key": "p7-test", "kind": "dispatch"}] if pending else []
    connection = Connection([None, events, 1])
    store = journal.Journal(connection, "a" * 64, 101)
    assert await store.kill("p7k-test", "stop") == expected
    statements = [op[1] for op in connection.operations if op[0] == "execute"]
    assert (
        "binance-spot-p7-kill" in statements[0]
        and "SELECT *" in statements[1]
        and "INSERT INTO" in statements[2]
        and all("7441001" not in sql for sql in statements)
    )
    assert connection.operations[-1] == ("commit",)


def dispatch_events(*, outcome="uncertain", observation=None):
    when = datetime.now(UTC) - timedelta(seconds=5)
    rows = [
        {
            "id": 1,
            "event_key": "p7-test",
            "kind": "claim",
            "recorded_at": when,
            "symbol": "BTCUSDT",
            "side": "BUY",
            "origin": "board",
            "time_in_force": "GTC",
            "limit_price": Decimal("100"),
            "quantity": Decimal("1"),
            "details": {},
        },
        {
            "id": 2,
            "event_key": "p7-test",
            "kind": "dispatch",
            "recorded_at": when,
            "details": {},
        },
    ]
    if outcome is not None:
        details = outcome if isinstance(outcome, dict) else {"status": outcome}
        rows.append(
            {"id": 3, "event_key": "p7-test", "kind": "outcome", "details": details}
        )
    if observation is not None:
        rows.append(
            {
                "id": 4,
                "event_key": "p7-test",
                "kind": "observation",
                "symbol": "BTCUSDT",
                "details": {
                    "status": observation,
                    "order_id": 101,
                    "order_time_ms": int(when.timestamp() * 1000),
                    "executed_quantity": "0",
                    "quote_quantity": "0",
                },
            }
        )
    return rows


@pytest.mark.parametrize("cancel", [False, True])
def test_kill_pending_rejects_outcome_before_dispatch(cancel):
    from app.services.brokers.binance.spot_live_pilot.projection import (
        ProjectionError,
        project,
    )

    rows = dispatch_events(outcome="accepted", observation="CANCELED")
    if cancel:
        rows[-1]["id"] = 7
        rows.extend(
            [
                {
                    "id": 4,
                    "event_key": "p7c-test",
                    "kind": "cancel_claim",
                    "details": {"order_key": "p7-test"},
                },
                {
                    "id": 5,
                    "event_key": "p7c-test",
                    "kind": "cancel_outcome",
                    "details": {"status": "accepted"},
                },
                {
                    "id": 6,
                    "event_key": "p7c-test",
                    "kind": "cancel_dispatch",
                    "details": {},
                },
            ]
        )
    else:
        rows[1]["id"], rows[2]["id"] = 3, 2
    rows.sort(key=lambda row: row["id"])
    assert journal._has_unresolved_dispatch(rows)
    with pytest.raises(ProjectionError, match="dispatch_after_outcome"):
        project(rows, now=datetime.now(UTC))


@pytest.mark.parametrize(
    "outcome,observation,expected",
    [
        (None, None, True),
        (None, "CANCELED", True),
        ("uncertain", None, True),
        ("uncertain", "NEW", True),
        ("accepted", "NEW", True),
        ("uncertain", "CANCELED", False),
        ("accepted", "CANCELED", False),
        ("accepted", "FILLED", True),
        ({"status": "not_sent", "proof": "client_pre_wire"}, None, False),
        ({"status": "not_sent"}, None, True),
        (
            {
                "status": "rejected",
                "proof": "binance_400",
                "http_status": 400,
                "binance_code": -1013,
                "reason": "order_filter_rejected",
            },
            None,
            False,
        ),
    ],
)
def test_kill_pending_requires_sender_and_broker_evidence(
    outcome, observation, expected
):
    assert (
        journal._has_unresolved_dispatch(
            dispatch_events(outcome=outcome, observation=observation)
        )
        is expected
    )


def test_kill_pending_rejects_terminal_observation_with_mismatched_bound_id():
    rows = dispatch_events(
        outcome={"status": "accepted", "order_id": 102}, observation="CANCELED"
    )
    assert journal._has_unresolved_dispatch(rows)


@pytest.mark.asyncio
async def test_uncertain_outcome_does_not_make_kill_report_complete():
    rows = dispatch_events(outcome="uncertain")

    class KillConnection(Connection):
        async def execute(self, statement, params=None):
            sql = str(statement)
            self.operations.append(("execute", sql, params))
            if "SELECT EXISTS" in sql:
                # The old outcome-exists query incorrectly considered this resolved.
                return Result(False)
            if "SELECT *" in sql:
                return Result(rows)
            return Result(1)

    store = journal.Journal(KillConnection(), "a" * 64, 101)
    assert await store.kill("p7k-test", "stop") == "kill_pending"


@pytest.mark.asyncio
async def test_kill_records_pending_if_journal_evidence_cannot_be_read(monkeypatch):
    connection = Connection([None, 1])
    store = journal.Journal(connection, "a" * 64, 101, writer_lease=False)

    async def unavailable():
        raise RuntimeError("synthetic read failure")

    monkeypatch.setattr(store, "events", unavailable)
    assert await store.kill("p7k-test", "stop") == "kill_pending"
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
        with pytest.raises(RuntimeError, match="journal_writer_lease_required"):
            await store.claim_order(order())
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


@pytest.mark.asyncio
async def test_evidence_rejects_replaced_fill_inside_serialized_transaction():
    old = {
        "trade_id": "17",
        "order_id": 101,
        "side": "BUY",
        "quantity": "0.5",
        "price": "100",
        "quote_quantity": "50",
        "commission": "0.00000010",
        "commission_asset": "BTC",
        "time_ms": 1798761600000,
    }
    previous = [{"kind": "fill", "symbol": "BTCUSDT", "trade_id": "17", "details": old}]
    connection = Connection([None, previous])
    store = journal.Journal(connection, "a" * 64, 101)
    with pytest.raises(ValueError, match="trade_history_conflict"):
        await store.record_evidence(
            order().key, "BTCUSDT", {}, [{**old, "trade_id": "18"}]
        )
    statements = [op[1] for op in connection.operations if op[0] == "execute"]
    assert "pg_advisory_xact_lock(7441001)" in statements[0]
    assert "SELECT kind,symbol,trade_id,details" in statements[1]
    assert not any("INSERT INTO" in statement for statement in statements)
    assert connection.operations[-1] == ("rollback",)
