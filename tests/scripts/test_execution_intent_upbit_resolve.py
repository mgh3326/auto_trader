"""hk 5441 — ``scripts/execution_intent_upbit_resolve.py`` (design B4, B30).

What the script treats as evidence, and what it refuses to treat as evidence.
"""

from __future__ import annotations

import ast
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from app.services.execution_intent_gateway.order_evidence import parse_order_reading
from app.services.strategy_sleeves import account_binding
from scripts import execution_intent_upbit_resolve as resolve

pytestmark = pytest.mark.unit

SOURCE = Path(resolve.__file__).read_text("utf-8")


def _reader(result: Any):
    calls: list[tuple[str | None, str | None]] = []

    async def read(order_uuid: str | None, identifier: str | None) -> Any:
        calls.append((order_uuid, identifier))
        if isinstance(result, Exception):
            raise result
        return result

    return read, calls


ORDER = {
    "uuid": "uuid-1",
    "state": "cancel",
    "executed_volume": "4.5",
    "remaining_volume": "5.5",
}


@pytest.mark.asyncio
async def test_a_returned_order_is_a_reading() -> None:
    read, calls = _reader(ORDER)
    reading, problem = await resolve._reading(read, "uuid-1", "child-0001")
    assert problem is None and reading is not None
    assert (reading.order_uuid, reading.state, reading.final) == (
        "uuid-1",
        "cancel",
        True,
    )
    assert reading.executed_volume == Decimal("4.5")
    assert calls == [("uuid-1", "child-0001")]


@pytest.mark.asyncio
async def test_plan_resolution_requires_the_same_order_terms_and_identifier() -> None:
    order = SimpleNamespace(
        symbol="KRW-BTC",
        side="buy",
        quantity=Decimal("0.01"),
        limit_price=Decimal("100000000"),
    )
    detail = {
        **ORDER,
        "market": "KRW-BTC",
        "side": "bid",
        "volume": "0.01",
        "price": "100000000",
        "identifier": "child-0001",
        "executed_volume": "0.01",
    }
    reader, _ = _reader(detail)
    reading, problem = await resolve._reading(
        reader, None, "child-0001", plan_order=order
    )
    assert problem is None and reading is not None
    for change in ({"market": "KRW-ETH"}, {"volume": "0.02"}, {"identifier": None}):
        reader, _ = _reader({**detail, **change})
        reading, problem = await resolve._reading(
            reader, None, "child-0001", plan_order=order
        )
        assert reading is None and problem == "order_mismatch"


@pytest.mark.asyncio
async def test_plan_resolution_does_not_read_a_different_configured_account(
    monkeypatch,
):
    order = SimpleNamespace(
        is_shadow=False,
        resolved=False,
        child_id=1,
        idempotency_key="lps:one",
        symbol="KRW-BTC",
        state="uncertain",
        order_uuid=None,
    )

    class Result:
        def all(self):
            return [("intent", "upbit:upbit:approved")]

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def scalars(self, statement):
            return SimpleNamespace(all=lambda: [])

        async def execute(self, statement):
            return Result()

        async def rollback(self):
            return None

    async def orders(session, intent_id):
        return [order]

    reader, calls = _reader(None)
    monkeypatch.setattr(resolve, "load_child_orders_for_intent", orders)
    monkeypatch.setattr(
        account_binding, "configured_upbit_account_ref", lambda: "upbit:upbit:other"
    )
    report = await resolve._resolve_orders(
        Session, reader=reader, commit=False, now=None, ledger_writer=None
    )
    assert report == [{"child_id": 1, "result": "account_mismatch"}]
    assert calls == []

    async def no_handoffs(*args, **kwargs):
        return []

    monkeypatch.setattr(resolve, "_move_handoffs", no_handoffs)
    summary = await resolve.run(
        commit=False, session_factory=Session, reader=reader, now=None
    )
    assert summary["orders"] == report
    assert summary["unresolved_orders"] == 1


@pytest.mark.asyncio
async def test_plan_resolution_repairs_a_missing_ledger_even_with_an_ack(monkeypatch):
    order = SimpleNamespace(
        is_shadow=False,
        resolved=False,
        child_id=1,
        idempotency_key="lps:one",
        symbol="KRW-BTC",
        side="buy",
        quantity=Decimal("0.01"),
        limit_price=Decimal("100000000"),
        state="accepted",
        order_uuid="uuid-1",
        broker_order_id="uuid-1",
    )
    ref = "upbit:upbit:approved"

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def scalars(self, statement):
            return SimpleNamespace(all=lambda: [])

        async def execute(self, statement):
            return SimpleNamespace(all=lambda: [("intent", ref)])

        async def rollback(self):
            return None

        async def commit(self):
            return None

    async def orders(session, intent_id):
        return [order]

    writes = []

    async def ledger_writer(found, reading):
        writes.append((found.child_id, reading.order_uuid))
        return "recorded"

    async def record(*args, **kwargs):
        return "recorded"

    detail = {
        **ORDER,
        "market": "KRW-BTC",
        "side": "bid",
        "volume": "0.01",
        "price": "100000000",
        "identifier": "lps:one",
        "executed_volume": "0.01",
    }
    reader, _ = _reader(detail)
    monkeypatch.setattr(resolve, "load_child_orders_for_intent", orders)
    monkeypatch.setattr(resolve, "record_child_order_evidence", record)
    monkeypatch.setattr(account_binding, "configured_upbit_account_ref", lambda: ref)
    report = await resolve._resolve_orders(
        Session, reader=reader, commit=True, now=None, ledger_writer=ledger_writer
    )
    assert writes == [(1, "uuid-1")]
    assert report[0]["live_order_ledger"] == "recorded"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("result", "problem"),
    [
        (None, "not_found_or_unreadable"),
        ({}, "not_found_or_unreadable"),
        ({"error": {"name": "order_not_found"}}, "not_found_or_unreadable"),
        (RuntimeError("timeout"), "read_failed:RuntimeError"),
        ({**ORDER, "uuid": "uuid-other"}, "uuid_mismatch"),
    ],
)
async def test_b4_not_found_and_a_failed_read_are_not_evidence(result, problem) -> None:
    read, _calls = _reader(result)
    reading, found = await resolve._reading(read, "uuid-1", "child-0001")
    assert reading is None and found == problem


@pytest.mark.parametrize(
    "body",
    [
        {**ORDER, "state": "unknown"},
        {**ORDER, "executed_volume": None},
        {**ORDER, "executed_volume": "-1"},
        {**ORDER, "executed_volume": "NaN"},
        {**ORDER, "uuid": ""},
        "text",
        [ORDER],
    ],
)
def test_an_incomplete_order_body_proves_nothing(body: Any) -> None:
    assert parse_order_reading(body) is None


def test_an_open_order_is_read_but_is_not_final() -> None:
    reading = parse_order_reading({**ORDER, "state": "wait", "executed_volume": "0"})
    assert reading is not None and reading.final is False


def test_the_script_previews_by_default() -> None:
    assert resolve._parser().parse_args([]).commit is False
    assert resolve._parser().parse_args(["--commit"]).commit is True


def test_the_script_calls_no_order_writing_function() -> None:
    called = {
        node.func.attr
        if isinstance(node.func, ast.Attribute)
        else getattr(node.func, "id", "")
        for node in ast.walk(ast.parse(SOURCE))
        if isinstance(node, ast.Call)
    }
    forbidden = {
        "place_buy_order",
        "place_sell_order",
        "place_market_buy_order",
        "place_market_sell_order",
        "cancel_orders",
        "cancel_and_reorder",
        "_place_order_impl",
        "cancel_order_impl",
        "modify_order_impl",
    }
    assert not called & forbidden
    # The journal is never updated from here: evidence sits beside it.
    assert "ExecutionChildRequest" not in SOURCE


def test_only_the_two_order_reads_are_imported_from_the_broker() -> None:
    imported = {
        alias.name
        for node in ast.walk(ast.parse(SOURCE))
        if isinstance(node, ast.ImportFrom)
        and node.module == "app.services.brokers.upbit.orders"
        for alias in node.names
    }
    assert imported == {"fetch_order_by_identifier", "fetch_order_detail"}


@pytest.mark.asyncio
@pytest.mark.parametrize("ledger", ["recorded", "present_open"])
async def test_a_terminal_plan_order_waits_for_ledger_reconcile(monkeypatch, ledger):
    order = SimpleNamespace(
        is_shadow=False,
        resolved=False,
        child_id=1,
        idempotency_key="lps:one",
        symbol="KRW-BTC",
        side="sell",
        quantity=Decimal("0.01"),
        limit_price=Decimal("100000000"),
        state="accepted",
        order_uuid="uuid-1",
        broker_order_id="uuid-1",
    )
    ref = "upbit:upbit:approved"

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def scalars(self, statement):
            return SimpleNamespace(all=lambda: [])

        async def execute(self, statement):
            return SimpleNamespace(all=lambda: [("intent", ref)])

        async def rollback(self):
            return None

        async def commit(self):
            return None

    async def orders(session, intent_id):
        return [order]

    async def ledger_writer(found, reading):
        return ledger

    recorded = []

    async def record(*args, **kwargs):
        recorded.append(kwargs)
        return "recorded"

    detail = {
        **ORDER,
        "market": "KRW-BTC",
        "side": "ask",
        "volume": "0.01",
        "price": "100000000",
        "identifier": "lps:one",
        "executed_volume": "0.002",
        "remaining_volume": "0.008",
    }
    reader, _ = _reader(detail)
    monkeypatch.setattr(resolve, "load_child_orders_for_intent", orders)
    monkeypatch.setattr(resolve, "record_child_order_evidence", record)
    monkeypatch.setattr(account_binding, "configured_upbit_account_ref", lambda: ref)
    report = await resolve._resolve_orders(
        Session, reader=reader, commit=True, now=None, ledger_writer=ledger_writer
    )
    assert recorded == []
    assert report[0]["result"] == "unresolved"
    assert report[0]["detail"] == "live_order_ledger_awaits_reconcile"
