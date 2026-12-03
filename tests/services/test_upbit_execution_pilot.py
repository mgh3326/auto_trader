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


@pytest.mark.parametrize("rate_limited", [False, True])
@pytest.mark.asyncio
async def test_cancel_once_and_record_only_uuid_backed_terminal(
    monkeypatch, rate_limited
):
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

    import httpx

    from app.services.brokers.upbit import client

    attempts = []

    async def transport(method, url, *, query_params, pre_send_hook):
        assert method == "DELETE" and query_params == {"uuid": ORDER_UUID}
        request = httpx.Request(method, url, params=query_params)

        async def send():
            attempts.append(request)
            if len(attempts) == 1 and rate_limited:
                return httpx.Response(429, request=request)
            raise httpx.ReadTimeout("synthetic timeout", request=request)

        return await client._retry_with_backoff(
            AsyncMock(),
            send,
            url=url,
            max_retries=0,
            retry_request_errors=False,
            preserve_rate_limit_response=True,
            pre_send_hook=pre_send_hook,
        )

    monkeypatch.setattr(client, "_request_with_auth", transport)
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
    await journal.append("kill", at=NOW)
    first = await pilot.run_once(journal, account="account", confirm=True)
    assert first["kind"] == "cancel_result"
    if rate_limited:
        assert first["rejection"] == "rate_limited"
        assert (await pilot.run_once(journal, account="account", confirm=True))[
            "state"
        ] == "awaiting_terminal"
        monkeypatch.setattr(pilot, "now", lambda: NOW + 2 * pilot.REST)
        second = await pilot.run_once(journal, account="account", confirm=True)
        assert second["kind"] == "cancel_result"
        assert second["rejection"] is None
        assert second["attempt"] != first["attempt"]
    else:
        assert first["rejection"] is None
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
    assert len(attempts) == (2 if rate_limited else 1)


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


@pytest.mark.asyncio
async def test_approved_exit_ladder_attributes_losses_to_the_actual_kst_day(
    monkeypatch,
):
    from datetime import timedelta
    from uuid import UUID

    from app.services.brokers.upbit import orders
    from app.services.strategy_sleeves import account_binding

    monkeypatch.setattr(
        account_binding, "configured_upbit_account_ref", lambda: "account"
    )
    monkeypatch.setattr(pilot, "now", lambda: NOW)
    journal = FakeJournal()
    start = NOW.replace(hour=0) - timedelta(hours=1)
    await journal.enroll("account", at=start)
    await journal.append("claim", at=start, key="b", signal_id="s", side="buy")
    await journal.append(
        "terminal", at=start, key="b", quantity="0.0004", funds="40000", fee="20"
    )
    await journal.append(
        "handoff",
        at=start,
        signal_id="s",
        account_ref="account",
        quantity="0.0004",
        market="KRW-BTC",
    )
    proposal = UUID("02800000-0000-4000-8000-000000000003")
    prior_uuid = "02800000-0000-4000-8000-000000000004"
    prior_trade = "02800000-0000-4000-8000-000000000005"
    rungs = []
    order_details = {}
    for order_id, trade_id, instant, funds in (
        (prior_uuid, prior_trade, start + timedelta(minutes=30), 23020),
        (ORDER_UUID, TRADE_UUID, start + timedelta(hours=2), 15020),
    ):
        price = Decimal(funds) / Decimal("0.0002")
        rungs.append(
            {
                "symbol": "BTC",
                "order_type": "limit",
                "approved_at": start,
                "broker_order_id": order_id,
                "quantity": "0.0002",
                "limit_price": price,
            }
        )
        order_details[order_id] = {
            "uuid": order_id,
            "market": "KRW-BTC",
            "side": "ask",
            "ord_type": "limit",
            "price": str(price),
            "volume": "0.0002",
            "executed_volume": "0.0002",
            "state": "done",
            "paid_fee": "10",
            "trades_count": 1,
            "trades": [
                {
                    "market": "KRW-BTC",
                    "uuid": trade_id,
                    "volume": "0.0002",
                    "funds": str(funds),
                    "created_at": instant.isoformat(),
                }
            ],
        }
    monkeypatch.setattr(journal, "approved_exit_rungs", AsyncMock(return_value=rungs))
    monkeypatch.setattr(
        orders, "fetch_order_detail", AsyncMock(side_effect=order_details.__getitem__)
    )
    settled = await pilot.settle_handoff(
        journal, account="account", signal="s", proposal_id=proposal
    )
    assert settled["realized_pnl"] == Decimal(-2000)
    assert settled["realized_pnl_by_kst_day"] == {
        "2026-11-30": Decimal(3000),
        "2026-12-01": Decimal(-5000),
    }


@pytest.mark.parametrize(
    ("quantity", "bid", "reason"),
    [
        ("0.00002", 102100000, "dust_below_min_order"),
        ("0.002", 102100000, "exit_above_order_cap"),
    ],
)
@pytest.mark.asyncio
async def test_exit_notional_outside_bounds_is_a_single_sticky_handoff(
    monkeypatch, quantity, bid, reason
):
    from app.mcp_server.tooling import order_execution
    from app.services import upbit_orderbook
    from app.services.strategy_sleeves import account_binding

    monkeypatch.setenv(pilot.ENABLE, "true")
    monkeypatch.setattr(pilot, "now", lambda: NOW)
    monkeypatch.setattr(
        account_binding, "configured_upbit_account_ref", lambda: "account"
    )
    monkeypatch.setattr(
        upbit_orderbook,
        "fetch_orderbook",
        AsyncMock(
            return_value={
                "market": "KRW-BTC",
                "timestamp": int(NOW.timestamp() * 1000),
                "orderbook_units": [{"bid_price": bid, "ask_price": bid + 1000}],
            }
        ),
    )
    place = AsyncMock()
    monkeypatch.setattr(order_execution, "_place_order_impl", place)
    journal = FakeJournal()
    await journal.enroll("account", at=NOW)
    await journal.append(
        "claim",
        at=NOW,
        key="buy",
        signal_id="s",
        side="buy",
        account_ref="account",
        arm="join_touch",
        market="KRW-BTC",
    )
    await journal.append(
        "terminal",
        at=NOW,
        key="buy",
        state="done",
        quantity=quantity,
        funds=str(Decimal(quantity) * 100000000),
        fee="0",
        last_fill_at=(NOW - pilot.HOLD).isoformat(),
    )
    for _ in range(2):
        assert await pilot.run_once(journal, account="account", confirm=True) == {
            "state": reason,
            "signal_id": "s",
        }
    handoffs = [event for event in await journal.events() if event["kind"] == "handoff"]
    assert len(handoffs) == 1 and handoffs[0]["quantity"] == Decimal(quantity)
    place.assert_not_awaited()


def test_offline_downgrade_emits_locked_evidence_guard_before_drop():
    import importlib.util
    from io import StringIO
    from pathlib import Path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    path = (
        Path(__file__).resolve().parents[2]
        / "alembic/versions/20261129_hk7372_upbit_pilot.py"
    )
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec and spec.loader
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    buffer = StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": buffer}
    )
    with Operations.context(context):
        migration.downgrade()
    sql = buffer.getvalue()
    assert (
        sql.index("IN ACCESS EXCLUSIVE MODE")
        < sql.index("IF EXISTS (SELECT FROM public.upbit_execution_pilot_events)")
        < sql.index("DROP TABLE public.upbit_execution_pilot_events")
    )


def test_stage1_limits_are_pinned():
    assert (pilot.ORDER_CAP, pilot.DAY_ORDERS, pilot.DAY_LOSS, pilot.EXPOSURE_CAP) == (
        Decimal(200_000),
        40,
        Decimal(100_000),
        Decimal(2_000_000),
    )
    pilot.assert_limits()
