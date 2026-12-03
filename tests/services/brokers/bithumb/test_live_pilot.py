"""Synthetic shapes from official Bithumb documentation.

https://apidocs.bithumb.com/docs/인증-토큰-생성하기
https://apidocs.bithumb.com/reference/주문-요청
https://apidocs.bithumb.com/reference/개별-주문-조회
https://apidocs.bithumb.com/reference/주문-취소-접수
https://apidocs.bithumb.com/reference/내-주문-및-체결-myorder
"""

import asyncio
import base64
import hashlib
import json
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import urlencode

import httpx
import pytest

from app.services.brokers.bithumb import pilot as lifecycle
from app.services.brokers.bithumb.pilot_client import PilotClient
from app.services.brokers.bithumb.pilot_policy import KST, OrderIntent, PilotRejected

PROBE = OrderIntent(
    "KRW-BTC", "bid", Decimal("95000000"), Decimal("0.0001"), True, True
)
NOW = datetime(2026, 12, 17, 12, tzinfo=KST)


class MemoryJournal:
    def __init__(self):
        self.rows = []

    async def events(self):
        return self.rows.copy()

    async def append(self, kind, claim, details):
        self.rows.append(
            {"kind": kind, "claim": claim, "details": details, "recorded_at": NOW}
        )


@pytest.fixture
def run_context(monkeypatch):
    from app.services.pilot_safety import check

    monkeypatch.setattr(
        check,
        "check_global_kill",
        AsyncMock(return_value=check.GlobalCheck(False, None, None)),
    )
    clock = MagicMock(wraps=datetime)
    clock.now.return_value = NOW
    monkeypatch.setattr(lifecycle, "datetime", clock)
    journal = MemoryJournal()
    client = MagicMock(spec=PilotClient)
    client.accounts.return_value = [
        {"currency": "KRW", "balance": "20000", "locked": "0"}
    ]
    client.chance.return_value = {
        "market": {"id": "KRW-BTC", "bid": {"min_total": "5000"}},
        "bid_fee": "0.001",
        "maker_bid_fee": "0.001",
    }
    client.orderbook.return_value = [
        {
            "market": "KRW-BTC",
            "timestamp": int(NOW.timestamp() * 1000),
            "orderbook_units": [{"bid_price": 100000000}],
        }
    ]
    socket = AsyncMock()

    @asynccontextmanager
    async def stream(_market):
        yield socket

    client.stream.side_effect = stream
    return journal, client, socket


@pytest.mark.asyncio
async def test_live_probe_claim_query_cancel_and_partial_fill(run_context):
    journal, client, socket = run_context
    client.accounts.side_effect = [
        client.accounts.return_value,
        httpx.ReadTimeout("unexpected repeat account read"),
    ]
    frames = asyncio.Queue()
    socket.recv.side_effect = frames.get

    async def submit(claim, intent):
        assert intent == PROBE
        assert [row["kind"] for row in journal.rows] == ["claim"]
        event = {
            "type": "myOrder",
            "code": "KRW-BTC",
            "side": "buy",
            "state": "trade",
            "client_order_id": claim,
            "trade_quantity": 0.00005,
            "trade_price": 95000000,
        }
        frames.put_nowait(json.dumps(event))
        await asyncio.sleep(0)
        return {"order_id": "synthetic-order", "client_order_id": claim}

    client.submit.side_effect = submit
    reads = iter(["wait", "cancel"])

    async def query(claim):
        return {
            "client_order_id": claim,
            "uuid": "synthetic-order",
            "market": "KRW-BTC",
            "side": "bid",
            "state": next(reads),
            "executed_volume": "0.00005",
            "executed_funds": "4750",
            "paid_fee": "4.75",
            "trades_count": 1,
            "trades": [
                {
                    "uuid": "synthetic-trade",
                    "created_at": NOW.isoformat(),
                    "volume": "0.00005",
                    "funds": "4750",
                }
            ],
        }

    async def cancel(claim):
        assert journal.rows[-1]["kind"] == "cancel_started"
        assert any(row["kind"] == "query" for row in journal.rows)
        assert claim == journal.rows[0]["claim"]
        raise httpx.ReadTimeout("synthetic timeout")

    client.query.side_effect = query
    client.cancel.side_effect = cancel
    pilot = lifecycle.Pilot(journal, client, "true")
    claim = await pilot.execute(PROBE, confirm=True)
    terminal = next(row for row in journal.rows if row["kind"] == "terminal")
    assert terminal["claim"] == claim
    assert terminal["details"]["outcome"] == "filled_before_cancel"
    assert terminal["details"]["executed_quantity"] == "0.00005"
    assert terminal["details"]["loss_by_kst_day"] == {
        NOW.date().isoformat(): "4.750000000000000000"
    }
    assert [row["kind"] for row in journal.rows].count("cancel_uncertain") == 1
    stream = next(row for row in journal.rows if row["kind"] == "myOrder")
    assert stream["details"]["events"][0]["trade_quantity"] == "0.00005"
    assert await pilot.recover() == []
    client.accounts.assert_awaited_once()
    client.cancel.assert_awaited_once()
    client.submit.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled,confirm", [("TRUE", True), ("true", False)])
async def test_live_requires_both_gates(run_context, enabled, confirm):
    journal, client, _ = run_context
    with pytest.raises(PilotRejected, match="live_confirmation_required"):
        await lifecycle.Pilot(journal, client, enabled).execute(PROBE, confirm=confirm)
    assert not journal.rows
    assert client.mock_calls == []


@pytest.mark.asyncio
async def test_submit_signs_exact_body_and_does_not_follow_redirect():
    requests = []

    def respond(request):
        requests.append(request)
        return httpx.Response(307, headers={"location": "https://invalid.example/"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), follow_redirects=True
    ) as http:
        client = PilotClient("synthetic-key", "synthetic-secret", http)
        with pytest.raises(httpx.HTTPStatusError):
            await client.submit("synthetic-claim", PROBE)
    (request,) = requests
    assert str(request.url) == "https://api.bithumb.com/v2/orders"
    body = json.loads(request.content)
    assert body["order_type"] == "limit"
    assert body["time_in_force"] == "post_only"
    assert body["client_order_id"] == "synthetic-claim"
    _, payload, _ = request.headers["authorization"].split(".")
    claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    assert claims["query_hash"] == hashlib.sha512(urlencode(body).encode()).hexdigest()
    assert claims["query_hash_alg"] == "SHA512"
    assert abs(claims["timestamp"] - int(time.time() * 1000)) < 5000


@pytest.mark.asyncio
async def test_unresolved_cancel_recovers_by_query_only(run_context, monkeypatch):
    journal, client, socket = run_context
    socket.recv.side_effect = asyncio.Queue().get
    monkeypatch.setattr(lifecycle, "_QUERY_ATTEMPTS", 1)

    async def submit(claim, *_):
        return {"order_id": "synthetic-order", "client_order_id": claim}

    async def query(claim):
        return {
            "client_order_id": claim,
            "uuid": "synthetic-order",
            "market": "KRW-BTC",
            "side": "bid",
            "state": state,
            "executed_volume": "0",
            "paid_fee": "0",
        }

    client.submit.side_effect = submit
    client.query.side_effect = query
    client.cancel.side_effect = httpx.ReadTimeout("synthetic timeout")
    pilot = lifecycle.Pilot(journal, client, "true")
    state = "wait"
    claim = await pilot.execute(PROBE, confirm=True)
    with pytest.raises(PilotRejected, match="unresolved_claim"):
        await pilot.execute(PROBE, confirm=True)
    state = "cancel"
    assert await pilot.recover() == [{"claim": claim, "terminal": True}]
    client.submit.assert_awaited_once()
    client.cancel.assert_awaited_once()


@pytest.mark.asyncio
async def test_daily_loss_blocks_dispatch(run_context):
    journal, client, socket = run_context
    socket.recv.side_effect = asyncio.Queue().get
    await journal.append(
        "terminal",
        "synthetic-order",
        {"loss_by_kst_day": {NOW.date().isoformat(): "9999"}},
    )
    with pytest.raises(PilotRejected, match="daily_loss_limit"):
        await lifecycle.Pilot(journal, client, "true").execute(PROBE, confirm=True)
    client.submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_twenty_claims_block_next_order(run_context):
    journal, client, _ = run_context
    for i in range(20):
        await journal.append("claim", str(i), {})
        await journal.append("terminal", str(i), {"loss_charge": "0"})
    with pytest.raises(PilotRejected, match="daily_order_limit"):
        await lifecycle.Pilot(journal, client, "true").execute(PROBE, confirm=True)
    client.submit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "before,after,reason",
    [
        (NOW, NOW + timedelta(seconds=6), "stale_probe_orderbook"),
        (
            NOW.replace(hour=23, minute=59, second=59),
            (NOW + timedelta(days=1)).replace(hour=0, minute=0, second=0),
            "kst_day_changed",
        ),
        (
            NOW.replace(day=31, hour=23, minute=59, second=59),
            datetime(2027, 1, 1, tzinfo=KST),
            "pilot_expired",
        ),
    ],
)
async def test_send_fence_after_claim_commit(
    run_context, monkeypatch, before, after, reason
):
    journal, client, socket = run_context
    socket.recv.side_effect = asyncio.Queue().get
    clock = lifecycle.datetime
    clock.now.return_value = before
    client.orderbook.return_value[0]["timestamp"] = int(before.timestamp() * 1000)
    append = journal.append

    async def slow_append(kind, claim, details):
        await append(kind, claim, details)
        if kind == "claim":
            clock.now.return_value = after

    monkeypatch.setattr(journal, "append", slow_append)
    client.submit.side_effect = httpx.ReadTimeout("unexpected POST")
    monkeypatch.setattr(lifecycle, "_QUERY_ATTEMPTS", 1)
    with pytest.raises(PilotRejected, match=reason):
        await lifecycle.Pilot(journal, client, "true").execute(PROBE, confirm=True)
    client.submit.assert_not_awaited()
    assert journal.rows[-1]["details"]["outcome"] == "not_sent"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "side,status,code,path,bound,terminal",
    [
        ("bid", 400, "invalid_price_bid", "/v2/orders", True, True),
        ("bid", 400, "under_price_limit_bid", "/v2/orders", True, True),
        ("ask", 400, "under_price_limit_ask", "/v2/orders", True, True),
        ("bid", 401, "out_of_scope", "/v2/orders", True, True),
        ("bid", 400, "out_of_scope", "/v2/orders", True, False),
        ("bid", 400, "under_price_limit_ask", "/v2/orders", True, False),
        ("bid", 400, "under_min_total_bid", "/v2/orders", True, False),
        ("bid", 401, "out_of_scope", "/v1/order", True, False),
        ("bid", 401, "out_of_scope", "/v2/orders", False, False),
        ("bid", 401, None, "/v2/orders", True, False),
    ],
)
async def test_documented_submit_rejection_pairs(
    run_context, monkeypatch, side, status, code, path, bound, terminal
):
    journal, client, socket = run_context
    socket.recv.side_effect = asyncio.Queue().get
    client.accounts.return_value.append(
        {
            "currency": "BTC",
            "balance": "0.001",
            "locked": "0",
            "unit_currency": "KRW",
            "avg_buy_price": "95000000",
            "avg_buy_price_modified": False,
        }
    )
    chance = client.chance.return_value
    chance.update(ask_fee="0.001", maker_ask_fee="0.001")
    chance["market"]["ask"] = {"min_total": "5000"}

    async def submit(claim, _intent):
        request = httpx.Request(
            "POST",
            f"https://api.bithumb.com{path}",
            json={"client_order_id": claim if bound else "other"},
        )
        response = (
            httpx.Response(status, json={"error": {"name": code}}, request=request)
            if code
            else httpx.Response(status, text="{", request=request)
        )
        response.raise_for_status()

    client.submit.side_effect = submit
    lookup = httpx.Request("GET", "https://api.bithumb.com/v1/order")
    client.query.side_effect = httpx.HTTPStatusError(
        "synthetic lookup miss",
        request=lookup,
        response=httpx.Response(
            404, json={"error": {"name": "order_not_found"}}, request=lookup
        ),
    )
    monkeypatch.setattr(lifecycle, "_QUERY_ATTEMPTS", 1)
    monkeypatch.setattr(lifecycle, "_SMALL_EXEC_OBSERVATION_SECONDS", 0)
    intent = OrderIntent(
        PROBE.market, side, PROBE.price, PROBE.quantity, True, side == "bid"
    )
    pilot = lifecycle.Pilot(journal, client, "true")
    claim = await pilot.execute(intent, confirm=True)
    assert journal.rows[0]["kind"] == "claim" and journal.rows[0]["claim"] == claim
    if terminal:
        assert journal.rows[-1]["kind"] == "terminal"
        assert journal.rows[-1]["claim"] == claim
        assert journal.rows[-1]["details"] == {
            "outcome": "rejected",
            "code": code,
            "loss_charge": "0",
        }
        client.query.assert_not_awaited()
    else:
        assert journal.rows[-1]["kind"] == "submit_uncertain"
        assert await pilot.recover() == [{"claim": claim, "terminal": False}]
    client.submit.assert_awaited_once()
    client.cancel.assert_not_awaited()


@pytest.mark.asyncio
async def test_realized_loss_uses_broker_trade_day(run_context):
    journal, client, _ = run_context
    claim = "synthetic-claim"
    await journal.append(
        "claim",
        claim,
        {
            "market": "KRW-BTC",
            "side": "ask",
            "quantity": "0.002",
            "basis": "5000000",
            "probe": False,
        },
    )
    client.query.return_value = {
        "client_order_id": claim,
        "uuid": "synthetic-order",
        "market": "KRW-BTC",
        "side": "ask",
        "state": "done",
        "executed_volume": "0.002",
        "executed_funds": "6000",
        "paid_fee": "2",
        "trades_count": 2,
        "trades": [
            {
                "uuid": "trade-1",
                "created_at": "2026-12-16T23:59:59+09:00",
                "volume": "0.001",
                "funds": "3000",
            },
            {
                "uuid": "trade-2",
                "created_at": "2026-12-17T00:00:01+09:00",
                "volume": "0.001",
                "funds": "3000",
            },
        ],
    }
    assert await lifecycle.Pilot(journal, client, "true").recover() == [
        {"claim": claim, "terminal": True}
    ]
    assert journal.rows[-1]["details"]["loss_by_kst_day"] == {
        "2026-12-16": "2001.000000000000000000",
        "2026-12-17": "2001.000000000000000000",
    }


def test_daily_sell_loss_rounds_up_to_readable_scale():
    basis = Decimal("90000000.123456789012")
    quantities = (Decimal("0.00005001"), Decimal("0.00004999"))
    fills = [
        {
            "uuid": f"fill-{day}",
            "created_at": f"2026-12-{day}T12:00:00+09:00",
            "volume": str(quantity),
            "funds": str(80000000 * quantity),
        }
        for day, quantity in zip((16, 17), quantities, strict=True)
    ]
    losses = lifecycle._realized_loss_by_day(
        {"trades": fills, "trades_count": 2},
        {"side": "ask", "basis": str(basis)},
        Decimal("0.0001"),
        Decimal("8000"),
        Decimal(0),
    )
    for day, quantity in zip((16, 17), quantities, strict=True):
        recorded = lifecycle.decimal_amount(str(losses[f"2026-12-{day}"]))
        exact = (basis - 80000000) * quantity
        assert exact <= recorded < exact + Decimal("1e-18")


@pytest.mark.asyncio
async def test_small_exec_records_websocket_frame_that_arrives_after_ack(
    run_context, monkeypatch
):
    journal, client, socket = run_context
    frames = asyncio.Queue()
    socket.recv.side_effect = frames.get
    append = journal.append

    async def submit(claim, *_):
        return {"order_id": "synthetic-order", "client_order_id": claim}

    async def append_with_delayed_frame(kind, claim, details):
        await append(kind, claim, details)
        if kind == "ack":
            event = {
                "type": "myOrder",
                "code": "KRW-BTC",
                "side": "buy",
                "state": "done",
                "client_order_id": claim,
            }
            asyncio.get_running_loop().call_later(
                0.01, frames.put_nowait, json.dumps(event)
            )

    client.submit.side_effect = submit
    monkeypatch.setattr(journal, "append", append_with_delayed_frame)
    intent = OrderIntent(
        PROBE.market, PROBE.side, PROBE.price, PROBE.quantity, True, False
    )
    await lifecycle.Pilot(journal, client, "true").execute(intent, confirm=True)
    assert [row["kind"] for row in journal.rows] == ["claim", "ack", "myOrder"]


def test_downgrade_locks_journal_before_evidence_check(monkeypatch):
    import importlib.util
    from pathlib import Path

    path = Path("alembic/versions/20261129_hk7392_bithumb_pilot.py")
    spec = importlib.util.spec_from_file_location("pilot_migration", path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    execute = MagicMock()
    monkeypatch.setattr(migration.op, "execute", execute)
    migration.downgrade()
    lock, evidence_check, drop, *_ = [call.args[0] for call in execute.call_args_list]
    assert lock == "LOCK TABLE review.bithumb_pilot_events IN ACCESS EXCLUSIVE MODE"
    assert "SELECT 1 FROM review.bithumb_pilot_events" in evidence_check
    assert drop == "DROP TABLE review.bithumb_pilot_events"
