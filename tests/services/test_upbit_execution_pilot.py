from contextlib import asynccontextmanager
from datetime import datetime
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from app.services import upbit_execution_pilot as pilot
from app.services.upbit_execution_pilot_journal import Journal

NOW = datetime(2026, 12, 1, 12, tzinfo=pilot.KST)
ORDER_UUID = "02800000-0000-4000-8000-000000000001"
TRADE_UUID = "02800000-0000-4000-8000-000000000002"


def test_tick_boundary_and_one_tick_spread():
    book = {"orderbook_units": [{"bid_price": 999500, "ask_price": 1001000}]}
    assert pilot.price_for("inside_tick", "buy", book) == Decimal("1000000")
    assert pilot.price_for("inside_tick", "sell", book) == Decimal("1000000")
    assert pilot.price_for("join_touch", "sell", book) == Decimal("1001000")
    assert pilot.price_for("taker_now", "sell", book) == Decimal("999500")
    book["orderbook_units"][0]["ask_price"] = 1000000
    assert pilot.price_for("inside_tick", "buy", book) is None


def test_terminal_requires_complete_matching_trade_evidence(monkeypatch):
    monkeypatch.setattr(pilot, "now", lambda: NOW)
    claim = {
        "key": "p1-test",
        "market": "KRW-BTC",
        "side": "buy",
        "price": "100000000",
        "quantity": "0.00049",
    }
    order = {
        "identifier": "p1-test",
        "market": "KRW-BTC",
        "side": "bid",
        "ord_type": "limit",
        "price": "100000000",
        "volume": "0.00049",
        "executed_volume": "0.00049",
        "state": "done",
        "uuid": ORDER_UUID,
        "paid_fee": "24.5",
        "trades_count": 1,
        "trades": [
            {
                "market": "KRW-BTC",
                "uuid": TRADE_UUID,
                "volume": "0.00049",
                "funds": "49000",
                "created_at": NOW.isoformat(),
            }
        ],
    }
    evidence = pilot.terminal_evidence(order, claim)
    assert evidence is not None
    assert evidence["quantity"] == "0.00049"
    assert evidence["fee"] == "24.5"
    with pytest.raises(ValueError, match="incomplete_trade_evidence"):
        pilot.terminal_evidence({**order, "trades": []}, claim)
    with pytest.raises(ValueError, match="order_identity_mismatch"):
        pilot.terminal_evidence({**order, "identifier": "wrong"}, claim)


class FakeJournal(Journal):
    def __init__(self):
        self.rows = []

    @asynccontextmanager
    async def runner_lock(self):
        yield AsyncMock()

    async def append(self, kind, *, at, **fields):
        event = {"kind": kind, "at": at.isoformat(), **fields}
        self.rows.append(event)
        return event

    async def events(self):
        return list(self.rows)

    async def killed(self):
        return any(row["kind"] == "kill" for row in self.rows)


@pytest.mark.asyncio
async def test_ambiguous_send_is_never_reposted(monkeypatch):
    from app.mcp_server.tooling import order_execution
    from app.services import upbit_orderbook
    from app.services.brokers.upbit import client, orders
    from app.services.strategy_sleeves import account_binding

    monkeypatch.setenv(pilot.ENABLE, "true")
    monkeypatch.setattr(pilot, "now", lambda: NOW)
    monkeypatch.setattr(
        account_binding, "configured_upbit_account_ref", lambda: "account"
    )
    monkeypatch.setattr(
        client, "fetch_my_coins", AsyncMock(return_value=[{"currency": "KRW"}])
    )
    monkeypatch.setattr(
        upbit_orderbook,
        "fetch_orderbook",
        AsyncMock(
            return_value={
                "market": "KRW-BTC",
                "timestamp": int(NOW.timestamp() * 1000),
                "orderbook_units": [{"bid_price": 100000000, "ask_price": 100001000}],
            }
        ),
    )
    monkeypatch.setattr(orders, "fetch_pending_orders", AsyncMock(return_value=[]))
    lookup = AsyncMock(side_effect=TimeoutError)
    monkeypatch.setattr(orders, "fetch_order_by_identifier", lookup)
    journal = FakeJournal()
    calls = []

    async def place(**kwargs):
        if kwargs["dry_run"]:
            return {"approval_hash": "synthetic-approval"}
        assert kwargs["approval_hash"] == "synthetic-approval"
        claim = (await journal.events())[-1]
        assert claim["kind"] == "claim"
        assert claim["key"] == kwargs["client_order_id"]
        await kwargs["pre_send_hook"]()
        calls.append(claim["key"])
        raise TimeoutError

    monkeypatch.setattr(order_execution, "_place_order_impl", place)
    await journal.enroll("account", at=NOW)
    assert await pilot.run_once(journal, account="account", confirm=False) == {
        "state": "dry_run"
    }
    assert (await pilot.run_once(journal, account="account", confirm=True))[
        "kind"
    ] == "uncertain"
    assert (await pilot.run_once(journal, account="account", confirm=True))[
        "kind"
    ] == "uncertain"
    assert [
        row["key"] for row in await journal.events() if row["kind"] == "claim"
    ] == calls
    lookup.assert_awaited_once_with(calls[0])


@pytest.mark.asyncio
async def test_cancel_once_and_record_only_uuid_backed_terminal(monkeypatch):
    from app.mcp_server.tooling import orders_modify_cancel
    from app.services.brokers.upbit import orders
    from app.services.strategy_sleeves import account_binding

    monkeypatch.setenv(pilot.ENABLE, "true")
    monkeypatch.setattr(
        account_binding, "configured_upbit_account_ref", lambda: "account"
    )
    monkeypatch.setattr(pilot, "now", lambda: NOW)
    journal = FakeJournal()
    order = {
        "identifier": "p1-test",
        "market": "KRW-BTC",
        "side": "bid",
        "ord_type": "limit",
        "price": "100000000",
        "volume": "0.00049",
        "executed_volume": "0",
        "state": "wait",
        "uuid": ORDER_UUID,
        "paid_fee": "0",
        "trades_count": 0,
        "trades": [],
    }
    monkeypatch.setattr(
        orders,
        "fetch_order_by_identifier",
        AsyncMock(return_value={"uuid": ORDER_UUID}),
    )
    monkeypatch.setattr(orders, "fetch_order_detail", AsyncMock(return_value=order))

    async def cancel(order_id, **kwargs):
        assert order_id == ORDER_UUID
        await kwargs["pre_send_hook"]()
        raise TimeoutError

    cancel_mock = AsyncMock(side_effect=cancel)
    monkeypatch.setattr(orders_modify_cancel, "cancel_order_impl", cancel_mock)
    await journal.enroll("account", at=NOW)
    await journal.append(
        "claim",
        at=NOW,
        key="p1-test",
        signal_id="signal",
        account_ref="account",
        market="KRW-BTC",
        side="buy",
        price=order["price"],
        quantity=order["volume"],
    )
    await journal.append("send_entered", at=NOW, key="p1-test", signal_id="signal")
    assert (await pilot.run_once(journal, account="account", confirm=True))[
        "state"
    ] == "awaiting_terminal"
    monkeypatch.setattr(pilot, "now", lambda: NOW + pilot.REST)
    assert (await pilot.run_once(journal, account="account", confirm=True))[
        "kind"
    ] == "uncertain"
    assert (await pilot.run_once(journal, account="account", confirm=True))[
        "state"
    ] == "awaiting_terminal"
    order["state"] = "cancel"
    terminal = await pilot.run_once(journal, account="account", confirm=True)
    assert (terminal["kind"], terminal["state"], terminal["quantity"]) == (
        "terminal",
        "cancel",
        "0",
    )
    cancel_mock.assert_awaited_once()


def test_no_create_is_bound_to_original_upbit_post_and_exact_error():
    import httpx

    from app.mcp_server.tooling.order_execution import _upbit_no_create_code

    def refusal(method, path, status, name):
        request = httpx.Request(method, f"https://api.upbit.com/v1/{path}")
        response = httpx.Response(
            status, json={"error": {"name": name}}, request=request
        )
        return httpx.HTTPStatusError("synthetic", request=request, response=response)

    assert (
        _upbit_no_create_code(
            refusal("POST", "orders", 400, "insufficient_funds_bid"), "buy"
        )
        == "insufficient_funds_bid"
    )
    for method, path, status, name in (
        ("GET", "order", 404, "order_not_found"),
        ("POST", "orders", 500, "insufficient_funds_bid"),
        ("POST", "orders", 400, "insufficient_funds_ask"),
        ("POST", "orders/test", 400, "insufficient_funds_bid"),
    ):
        assert _upbit_no_create_code(refusal(method, path, status, name), "buy") is None


def test_entry_window_reserves_hold_and_both_rest_windows():
    end = datetime.combine(pilot.END, datetime.max.time(), tzinfo=pilot.KST)
    assert pilot.entry_window_open(end - pilot.HOLD - 2 * pilot.REST)
    assert not pilot.entry_window_open(end - pilot.HOLD - pilot.REST)


@pytest.mark.asyncio
async def test_sell_non_send_can_resume_but_verified_basis_can_block(monkeypatch):
    from app.mcp_server.tooling import order_execution
    from app.services import upbit_orderbook
    from app.services.strategy_sleeves import account_binding

    monkeypatch.setenv(pilot.ENABLE, "true")
    monkeypatch.setattr(pilot, "now", lambda: NOW)
    monkeypatch.setattr(
        account_binding, "configured_upbit_account_ref", lambda: "account"
    )
    place = AsyncMock()
    monkeypatch.setattr(order_execution, "_place_order_impl", place)
    journal = FakeJournal()
    await journal.enroll("account", at=NOW)
    await journal.append(
        "claim",
        at=NOW,
        side="buy",
        key="entry",
        signal_id="s",
        account_ref="account",
        market="KRW-BTC",
        arm="taker_now",
    )
    await journal.append(
        "terminal",
        at=NOW,
        key="entry",
        state="done",
        quantity="0.0004",
        funds="40000",
        fee="20",
        last_fill_at=(NOW - pilot.HOLD).isoformat(),
    )
    await journal.append(
        "claim", at=NOW, side="sell", key="miss", signal_id="s", account_ref="account"
    )
    await journal.append("terminal", at=NOW, key="miss", state="not_sent", quantity="0")
    monkeypatch.setattr(
        upbit_orderbook,
        "fetch_orderbook",
        AsyncMock(
            return_value={
                "market": "KRW-BTC",
                "timestamp": int(NOW.timestamp() * 1000),
                "orderbook_units": [{"bid_price": 99000000, "ask_price": 99001000}],
            }
        ),
    )
    decision = await pilot.run_once(journal, account="account", confirm=True)
    assert decision["reason"] == "exit_blocked_by_loss_guard"
    handoff = await pilot.run_once(journal, account="account", confirm=True)
    assert handoff == {"state": "exit_blocked_by_loss_guard", "signal_id": "s"}
    assert (await journal.events())[-1]["kind"] == "handoff"
    place.assert_not_awaited()


@pytest.mark.asyncio
async def test_handoff_settles_only_exact_approved_card_fill(monkeypatch):
    from uuid import UUID

    from app.services.brokers.upbit import orders
    from app.services.strategy_sleeves import account_binding

    journal = FakeJournal()
    await journal.enroll("account", at=NOW)
    await journal.append("claim", at=NOW, key="b", signal_id="s", side="buy")
    await journal.append(
        "terminal", at=NOW, key="b", quantity="0.0004", funds="40000", fee="20"
    )
    await journal.append(
        "handoff",
        at=NOW,
        signal_id="s",
        account_ref="account",
        quantity="0.0004",
        market="KRW-BTC",
    )
    proposal = UUID("02800000-0000-4000-8000-000000000003")
    approved = AsyncMock(
        return_value=[
            {
                "symbol": "BTC",
                "order_type": "limit",
                "approved_at": NOW,
                "broker_order_id": ORDER_UUID,
                "quantity": "0.0004",
                "limit_price": "99000000",
            }
        ]
    )
    monkeypatch.setattr(journal, "approved_exit_rungs", approved)
    monkeypatch.setattr(
        account_binding, "configured_upbit_account_ref", lambda: "account"
    )
    monkeypatch.setattr(pilot, "now", lambda: NOW)
    order = {
        "uuid": ORDER_UUID,
        "market": "KRW-BTC",
        "side": "ask",
        "ord_type": "limit",
        "price": "99000000",
        "volume": "0.0004",
        "executed_volume": "0.0004",
        "state": "wait",
        "paid_fee": "19.8",
        "trades_count": 1,
        "trades": [
            {
                "market": "KRW-BTC",
                "uuid": TRADE_UUID,
                "volume": "0.0004",
                "funds": "39600",
                "created_at": NOW.isoformat(),
            }
        ],
    }
    lookup = AsyncMock(return_value=order)
    monkeypatch.setattr(orders, "fetch_order_detail", lookup)
    assert await pilot.settle_handoff(
        journal, account="other", signal="s", proposal_id=proposal
    ) == {"state": "handoff_not_bound"}
    assert await pilot.settle_handoff(
        journal, account="account", signal="s", proposal_id=proposal
    ) == {"state": "card_evidence_unproven"}
    order["state"] = "done"
    evidence = await pilot.settle_handoff(
        journal, account="account", signal="s", proposal_id=proposal
    )
    assert evidence["realized_pnl"] == Decimal("-439.8")
    assert evidence == await pilot.settle_handoff(
        journal, account="account", signal="s", proposal_id=proposal
    )
    approved.assert_awaited_with(proposal, thesis="upbit_p1_handoff:s")
    assert lookup.await_count == 2


@pytest.mark.asyncio
async def test_committed_kill_refuses_send_marker_under_transition_lock():
    from app.services.upbit_execution_pilot_journal import PilotTransitionRefused

    calls = []

    class Session:
        @asynccontextmanager
        async def begin(self):
            calls.append("begin")
            try:
                yield
            finally:
                calls.append("end")

        async def execute(self, statement, params):
            calls.append(str(statement))

        async def scalar(self, statement):
            calls.append(str(statement))
            return True

    @asynccontextmanager
    async def sessions():
        yield Session()

    journal = Journal(sessions)
    with pytest.raises(PilotTransitionRefused, match="pilot_killed"):
        await journal.append("send_entered", at=NOW, key="test")
    assert calls[0] == "begin"
    assert "pg_advisory_xact_lock" in calls[1]
    assert "'kill'" in calls[2]
    assert calls[3:] == ["end"]


@pytest.mark.asyncio
async def test_entry_leaves_a_daily_exit_slot(monkeypatch):
    from app.services import upbit_orderbook
    from app.services.strategy_sleeves import account_binding

    monkeypatch.setenv(pilot.ENABLE, "true")
    monkeypatch.setattr(pilot, "now", lambda: NOW)
    monkeypatch.setattr(
        account_binding, "configured_upbit_account_ref", lambda: "account"
    )
    book = AsyncMock()
    monkeypatch.setattr(upbit_orderbook, "fetch_orderbook", book)
    journal = FakeJournal()
    await journal.enroll("account", at=NOW)
    for index in range(pilot.DAY_ORDERS - 1):
        await journal.append(
            "claim", at=NOW, side="buy", key=str(index), account_ref="account"
        )
        await journal.append(
            "terminal", at=NOW, key=str(index), quantity="0", state="not_sent"
        )
    assert await pilot.run_once(journal, account="account", confirm=True) == {
        "state": "order_cap"
    }
    book.assert_not_awaited()


@pytest.mark.asyncio
async def test_preview_buy_price_guard_records_round_and_advances_to_join_touch(
    monkeypatch,
):
    from app.mcp_server.tooling import order_execution
    from app.services import upbit_orderbook
    from app.services.brokers.upbit import client, orders
    from app.services.strategy_sleeves import account_binding

    monkeypatch.setenv(pilot.ENABLE, "true")
    monkeypatch.setattr(pilot, "now", lambda: NOW)
    monkeypatch.setattr(
        account_binding, "configured_upbit_account_ref", lambda: "account"
    )
    monkeypatch.setattr(
        client, "fetch_my_coins", AsyncMock(return_value=[{"currency": "KRW"}])
    )
    monkeypatch.setattr(orders, "fetch_pending_orders", AsyncMock(return_value=[]))
    book = {
        "market": "KRW-BTC",
        "timestamp": int(NOW.timestamp() * 1000),
        "orderbook_units": [{"bid_price": 100000000, "ask_price": 100001000}],
    }
    monkeypatch.setattr(
        upbit_orderbook, "fetch_orderbook", AsyncMock(return_value=book)
    )
    place = AsyncMock(
        side_effect=[
            {
                "success": False,
                "error": "Order preview failed: Buy price 100001000.0 exceeds current price 100000000.0",
            },
            {"success": False, "error": "synthetic unrelated refusal"},
        ]
    )
    monkeypatch.setattr(order_execution, "_place_order_impl", place)
    journal = FakeJournal()
    await journal.enroll("account", at=NOW)

    skipped = await pilot.run_once(journal, account="account", confirm=True)
    assert skipped["reason"] == "entry_blocked_by_buy_price_guard"
    assert skipped["arm"] == "taker_now"
    assert skipped["book"] == book
    assert skipped["guard_current_price"] == Decimal(100000000)
    assert skipped["receipt_at"] == NOW.isoformat()

    result = await pilot.run_once(journal, account="account", confirm=True)
    assert result["reason"] == "approval_preview_refused"
    assert [call.kwargs["price"] for call in place.await_args_list] == [
        100001000,
        100000000,
    ]
    assert all(call.kwargs["dry_run"] for call in place.await_args_list)
    assert all(row["kind"] != "claim" for row in await journal.events())
