import asyncio
import sqlite3
from contextlib import closing
from datetime import datetime
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from app.services import upbit_execution_pilot as pilot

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


def test_journal_commits_before_return_and_refuses_rewrites(tmp_path):
    path = tmp_path / "journal.sqlite3"
    with closing(pilot.Journal(path, initialize=True)) as journal:
        claim = journal.append("claim", key="p1-test")
        with closing(pilot.Journal(path)) as observer:
            assert observer.events() == [claim]
            observer.append("kill")
        assert journal.killed()
        with pytest.raises(sqlite3.IntegrityError, match="append only"):
            journal.connection.execute("DELETE FROM events")


def test_ambiguous_send_is_never_reposted(tmp_path, monkeypatch):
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
    path = tmp_path / "journal.sqlite3"
    calls = []

    async def place(**kwargs):
        if kwargs["dry_run"]:
            return {"approval_hash": "synthetic-approval"}
        assert kwargs["approval_hash"] == "synthetic-approval"
        with closing(pilot.Journal(path)) as observer:
            claim = observer.events()[-1]
            assert claim["kind"] == "claim"
            assert claim["key"] == kwargs["client_order_id"]
        await kwargs["pre_send_hook"]()
        calls.append(claim["key"])
        raise TimeoutError

    monkeypatch.setattr(order_execution, "_place_order_impl", place)
    with closing(pilot.Journal(path, initialize=True)) as journal:
        journal.append("enrolled", account_ref="account")
        assert asyncio.run(
            pilot.run_once(journal, account="account", confirm=False)
        ) == {"state": "dry_run"}
        assert (
            asyncio.run(pilot.run_once(journal, account="account", confirm=True))[
                "kind"
            ]
            == "uncertain"
        )
    with closing(pilot.Journal(path)) as journal:
        assert (
            asyncio.run(pilot.run_once(journal, account="account", confirm=True))[
                "kind"
            ]
            == "uncertain"
        )
        assert [
            row["key"] for row in journal.events() if row["kind"] == "claim"
        ] == calls
    lookup.assert_awaited_once_with(calls[0])


def test_cancel_once_and_record_only_uuid_backed_terminal(tmp_path, monkeypatch):
    from app.mcp_server.tooling import orders_modify_cancel
    from app.services.brokers.upbit import orders
    from app.services.strategy_sleeves import account_binding

    monkeypatch.setenv(pilot.ENABLE, "true")
    monkeypatch.setattr(
        account_binding, "configured_upbit_account_ref", lambda: "account"
    )
    monkeypatch.setattr(pilot, "now", lambda: NOW)
    path = tmp_path / "journal.sqlite3"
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
    with closing(pilot.Journal(path, initialize=True)) as journal:
        journal.append("enrolled", account_ref="account")
        journal.append(
            "claim",
            key="p1-test",
            signal_id="signal",
            account_ref="account",
            market="KRW-BTC",
            side="buy",
            price=order["price"],
            quantity=order["volume"],
        )
        journal.append("send_entered", key="p1-test", signal_id="signal")
        assert (
            asyncio.run(pilot.run_once(journal, account="account", confirm=True))[
                "state"
            ]
            == "awaiting_terminal"
        )
        monkeypatch.setattr(pilot, "now", lambda: NOW + pilot.REST)
        assert (
            asyncio.run(pilot.run_once(journal, account="account", confirm=True))[
                "kind"
            ]
            == "uncertain"
        )
        assert (
            asyncio.run(pilot.run_once(journal, account="account", confirm=True))[
                "state"
            ]
            == "awaiting_terminal"
        )
        order["state"] = "cancel"
        terminal = asyncio.run(pilot.run_once(journal, account="account", confirm=True))
        assert (terminal["kind"], terminal["state"], terminal["quantity"]) == (
            "terminal",
            "cancel",
            "0",
        )
    cancel_mock.assert_awaited_once()
