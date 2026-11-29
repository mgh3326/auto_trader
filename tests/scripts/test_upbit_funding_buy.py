import json
import sqlite3
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from scripts import upbit_funding_buy as funding


def test_target_respects_cross_window_and_price_cap():
    current = datetime.now(UTC)
    policy = funding.Policy(
        "KRW-USDT",
        Decimal(20000),
        Decimal(1501),
        current + timedelta(hours=1),
        Decimal(10),
        "new",
    )
    book = funding.Book(Decimal(1500), Decimal(1501), current, current, "rest")
    claim = funding.Claim("existing", book.bid, Decimal(10))
    assert funding.target(policy, book, None, current) == book.bid
    assert funding.target(policy, book, claim, current) is None
    near_deadline = policy.deadline - timedelta(minutes=10)
    assert funding.target(policy, book, claim, near_deadline) is None
    assert (
        funding.target(policy, book, claim, near_deadline, cross_before_deadline=True)
        == book.ask
    )


def test_unresolved_claim_blocks_restart_and_is_append_only(tmp_path):
    path = tmp_path / "journal.sqlite3"
    journal = funding.Journal(path)
    journal.add("claim", claim="one")
    journal.db.close()
    with sqlite3.connect(path) as db:
        with pytest.raises(sqlite3.IntegrityError, match="append only"):
            db.execute("DELETE FROM events")
    reopened = funding.Journal(path)
    current = datetime.now(UTC)
    policy = funding.Policy(
        "KRW-USDT",
        Decimal(20000),
        Decimal(1501),
        current + timedelta(hours=1),
        Decimal(10),
        "new",
    )
    book = funding.Book(Decimal(1500), Decimal(1501), current, current, "rest")
    with pytest.raises(ValueError, match="unresolved_prior_claim"):
        reopened.start(
            policy,
            "account",
            book,
            balance=Decimal(0),
            quantity_to_acquire=Decimal(10),
            cross_before_deadline=False,
        )
    reopened.db.close()


def test_cancel_requires_complete_uuid_bound_fill_evidence():
    fixture = (
        Path(__file__).parents[1] / "fixtures" / "upbit_funding_buy" / "order.json"
    )
    row = json.loads(fixture.read_text())
    policy = funding.Policy(
        "KRW-USDT", Decimal(20000), Decimal(1501), datetime.now(UTC), Decimal(10), "new"
    )
    claim = funding.Claim(row["identifier"], Decimal(1500), Decimal(10), row["uuid"])
    result = funding.evidence(row, policy, claim)
    assert (result.state, result.qty, result.funds, result.fee) == (
        "cancel",
        4,
        6000,
        3,
    )
    row["trades"] = []
    with pytest.raises(ValueError, match="fill_quantity_mismatch"):
        funding.evidence(row, policy, claim)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reprice", [False, True], ids=["cross-refusal", "partial-fill-reprice"]
)
async def test_passive_order_lifecycle(tmp_path, monkeypatch, reprice):
    from app.mcp_server.tooling import live_order_ledger, order_execution
    from app.services.brokers.upbit import client, orders

    current = datetime.now(UTC)
    clock = current
    policy = funding.Policy(
        "KRW-USDT",
        Decimal(20000),
        Decimal(1501),
        current + timedelta(minutes=11),
        Decimal(10),
        "new",
    )
    arrival = funding.Book(Decimal(1500), Decimal(1501), current, current, "rest")
    journal = funding.Journal(tmp_path / "journal.sqlite3")
    events = []
    sent = {}

    class Books:
        async def read(self):
            bid = 1501 if reprice and clock > current else 1500
            return funding.Book(Decimal(bid), Decimal(bid + 1), clock, clock, "rest")

    async def tick(_seconds):
        nonlocal clock
        clock += timedelta(minutes=2 if clock == current else 10)

    async def chance(_market):
        return {
            "market": {"bid": {"min_total": "5000"}},
            "ask_account": {"currency": "USDT", "balance": "1", "locked": "2"},
            "bid_fee": "0.0005",
            "maker_bid_fee": "0.0005",
        }

    async def ticker(_markets, *, use_cache):
        assert not use_cache
        return {policy.market: 1501 if reprice else 1500}

    async def place(**kwargs):
        if kwargs["dry_run"]:
            return {"success": True, "approval_hash": "fake"}
        key = kwargs["client_order_id"]
        assert journal.db.execute(
            "SELECT kind FROM events WHERE claim=?", (key,)
        ).fetchone() == ("claim",)
        await kwargs["pre_send_hook"]()
        second = bool(events)
        if second:
            assert events == ["place", "cancel"]
            assert journal.db.execute(
                "SELECT kind FROM events ORDER BY id DESC LIMIT 2"
            ).fetchall() == [("claim",), ("terminal",)]
        assert (kwargs["price"], kwargs["quantity"]) == (
            (1501, 6) if second else (1500, 10)
        )
        events.append("place")
        sent.update(
            {
                "identifier": key,
                "uuid": (
                    "44444444-4444-4444-8444-444444444444"
                    if second
                    else "11111111-1111-4111-8111-111111111111"
                ),
                "market": policy.market,
                "side": "bid",
                "ord_type": "limit",
                "price": str(kwargs["price"]),
                "volume": str(kwargs["quantity"]),
                "state": "wait",
                "executed_volume": "0",
                "paid_fee": "0",
                "trades": [],
            }
        )
        return await live_order_ledger._record_live_order(
            broker="upbit",
            account_scope="upbit_live",
            market="crypto",
            normalized_symbol=policy.market,
            exchange=None,
            market_symbol=policy.market,
            side="buy",
            order_kind="limit",
            currency="KRW",
            order_no=sent["uuid"],
            order_time=None,
            rt_cd="0",
            response_message=None,
            dry_run_result={
                "price": kwargs["price"],
                "quantity": kwargs["quantity"],
                "estimated_value": kwargs["price"] * kwargs["quantity"],
            },
            execution_result=sent.copy(),
            reason=None,
            exit_reason=None,
            thesis=kwargs["thesis"],
            strategy=kwargs["strategy"],
            target_price=None,
            stop_loss=None,
            min_hold_days=None,
            notes=None,
            indicators_snapshot=None,
            idempotency_key=key,
        )

    async def lookup(_key):
        return sent.copy()

    async def cancel(uuids, *, pre_send_hook):
        early = clock < policy.deadline
        assert not early or reprice
        await pre_send_hook()
        if early:
            sent.update(
                executed_volume="4",
                paid_fee="3",
                trades=[
                    {
                        "uuid": "33333333-3333-4333-8333-333333333333",
                        "price": "1500",
                        "volume": "4",
                        "funds": "6000",
                    }
                ],
            )
        events.append("cancel")
        sent["state"] = "cancel"
        return [{"uuid": uuids[0]}]

    monkeypatch.setattr(funding, "STATE", tmp_path)
    monkeypatch.setattr(funding, "now", lambda: clock)
    monkeypatch.setattr(funding, "monotonic", lambda: (clock - current).total_seconds())
    monkeypatch.setattr(funding.asyncio, "sleep", tick)
    monkeypatch.setattr(funding.Runner, "check_account", lambda self: None)
    monkeypatch.setattr(client, "order_chance", chance)
    monkeypatch.setattr(client, "fetch_multiple_current_prices", ticker)
    monkeypatch.setattr(
        live_order_ledger, "_save_live_order_ledger", AsyncMock(return_value=1)
    )
    monkeypatch.setattr(live_order_ledger, "publish_place_time_forecast", AsyncMock())
    monkeypatch.setattr(order_execution, "_place_order_impl", place)
    monkeypatch.setattr(orders, "fetch_order_by_identifier", lookup)
    monkeypatch.setattr(orders, "fetch_order_detail", lookup)
    monkeypatch.setattr(orders, "cancel_orders", cancel)
    try:
        summary = await funding.Runner(
            policy, Books(), journal, "test", cross_before_deadline=not reprice
        ).run(arrival, confirm=True)
        assert summary["reason"] == "deadline"
        assert summary["quantity_to_acquire"] == 10
        if reprice:
            assert events == ["place", "cancel", "place", "cancel"]
            assert summary["acquired_qty"] == 4
            assert summary["remaining_qty"] == 6
            assert summary["remaining_krw"] == 13997
        else:
            assert events == ["place", "cancel"]
            assert summary["acquired_qty"] == 0
            assert summary["remaining_qty"] == 10
            refused = journal.db.execute(
                "SELECT body FROM events WHERE kind='refused'"
            ).fetchone()
            assert json.loads(refused[0])["reason"] == "above_last_trade"
            assert json.loads(refused[0])["last_trade"] == 1500
    finally:
        journal.db.close()


@pytest.mark.parametrize(("mode", "goal"), [("top_up", 7), ("new", 10)])
def test_cli_dry_run_sizes_quantity_under_fee_inclusive_cap(
    tmp_path, monkeypatch, capsys, mode, goal
):
    import sys

    from app.services.brokers.upbit import client

    current = datetime.now(UTC)
    policy = tmp_path / "policy.json"
    policy.write_text(
        json.dumps(
            {
                "market": "KRW-USDT",
                "total_krw": "12000",
                "target_qty": "10",
                "mode": mode,
                "max_price": "1501",
                "deadline_kst": (current + timedelta(hours=1))
                .astimezone(funding.ZoneInfo("Asia/Seoul"))
                .isoformat(),
            }
        )
    )

    async def read(markets):
        assert markets == ["KRW-USDT"]
        return {
            "KRW-USDT": (
                {
                    "market": "KRW-USDT",
                    "timestamp": int(current.timestamp() * 1000),
                    "orderbook_units": [{"bid_price": "1500", "ask_price": "1501"}],
                },
                current,
            )
        }, {}

    chance = AsyncMock(
        return_value={
            "market": {"bid": {"min_total": "5000"}},
            "ask_account": {"currency": "USDT", "balance": "1", "locked": "2"},
            "bid_fee": "0.0005",
            "maker_bid_fee": "0.0005",
        }
    )
    monkeypatch.setattr(client, "order_chance", chance)
    monkeypatch.setattr(funding, "now", lambda: current)
    monkeypatch.setattr(funding, "fetch_orderbooks", read)
    monkeypatch.setattr(funding, "STATE", tmp_path / "absent")
    monkeypatch.setattr(
        sys, "argv", ["upbit_funding_buy", "run", "--policy", str(policy)]
    )
    assert funding.main() == 0
    output = json.loads(capsys.readouterr().out)
    assert output["dry_run"] is True
    assert Decimal(output["current_balance"]) == 3
    assert Decimal(output["quantity_to_acquire"]) == goal
    assert output["cross_before_deadline"] is False
    first = output["first_order"]
    volume = Decimal(first["volume"])
    assert Decimal(first["price"]) == 1500
    assert volume == Decimal(output["expected_quantity"])
    assert Decimal(output["estimated_fee_krw"]) == volume * Decimal("0.75")
    assert volume * Decimal("1500.75") <= 12000
    assert volume == 7 if mode == "top_up" else Decimal(7) < volume < Decimal(8)
    chance.assert_awaited_once_with("KRW-USDT")
    assert not funding.STATE.exists()


@pytest.mark.asyncio
async def test_websocket_requests_default_format_and_uses_received_book(monkeypatch):
    from contextlib import asynccontextmanager

    import websockets.asyncio.client

    current = datetime.now(UTC)
    market = "KRW-USDT"
    subscription = []

    class Socket:
        async def send(self, message):
            subscription.extend(json.loads(message))

        async def __aiter__(self):
            yield json.dumps(
                {
                    "type": "orderbook",
                    "code": market,
                    "timestamp": int(current.timestamp() * 1000),
                    "orderbook_units": [{"bid_price": 1500, "ask_price": 1501}],
                }
            )

    @asynccontextmanager
    async def connect(*_args, **_kwargs):
        yield Socket()

    async def no_rest(_markets):
        pytest.fail("a fresh streaming book should serve this read")

    monkeypatch.setattr(websockets.asyncio.client, "connect", connect)
    monkeypatch.setattr(funding, "now", lambda: current)
    monkeypatch.setattr(funding, "fetch_orderbooks", no_rest)
    books = funding.Books(market)
    await books.stream()

    assert subscription[-1] == {"format": "DEFAULT"}
    book = await books.read()
    assert (book.source, book.bid, book.ask) == ("websocket", 1500, 1501)
