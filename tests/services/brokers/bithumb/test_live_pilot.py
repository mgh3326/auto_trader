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
from datetime import datetime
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
    clock = MagicMock()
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
    assert terminal["details"]["loss_charge"] == "4.75"
    assert [row["kind"] for row in journal.rows].count("cancel_uncertain") == 1
    stream = next(row for row in journal.rows if row["kind"] == "myOrder")
    assert stream["details"]["events"][0]["trade_quantity"] == "0.00005"
    assert await pilot.recover() == []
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
    await journal.append("terminal", "synthetic-order", {"loss_charge": "9999"})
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
