"""Fixtures use Binance USD-M account, trade and market-data response fields.

https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/trade
"""

import datetime as dt
import inspect
import time
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from scripts import binance_usdm_live_pilot as pilot

pytestmark = pytest.mark.unit


class MemoryJournal:
    def __init__(self, events=None):
        self.rows = events or {}
        self.check = AsyncMock()

    async def events(self):
        return self.rows.copy()

    async def append(self, key, kind, details):
        if key in self.rows:
            return False
        self.rows[key] = details
        return True


@pytest.mark.asyncio
async def test_envelope_rejected_before_claim():
    journal = MemoryJournal()
    with pytest.raises(pilot.ReadinessError, match="entry_envelope_changed"):
        await pilot.send(
            AsyncMock(),
            journal,
            "account",
            symbol="BTCUSDT",
            side="BUY",
            qty=Decimal(1),
            signal="signal",
            exit_order=False,
        )
    assert journal.rows == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario", ["pre-wire", "binance-rejection", "stale-exchange-time"]
)
async def test_proven_zero_send_becomes_terminal(monkeypatch, scenario):
    monkeypatch.setenv("BINANCE_USDM_LIVE_PILOT_ENABLED", "true")
    wire_calls = []

    def wire(request):
        wire_calls.append(request.method)
        return httpx.Response(400, json={"code": -1021, "msg": "invalid timestamp"})

    client = pilot.ReadinessClient("key", "secret", transport=httpx.MockTransport(wire))
    journal = MemoryJournal()
    # Exercise the same wire behavior on the previous head, which did not
    # carry the exchange timestamp through the send interface.
    exchange_time = time.time_ns() // 1_000_000
    if scenario == "stale-exchange-time":
        exchange_time -= 2300
    quote_fields = (
        {"quote_time_ms": exchange_time}
        if "quote_time_ms" in inspect.signature(pilot.send).parameters
        else {}
    )
    try:
        await pilot.send(
            client,
            journal,
            "account",
            symbol="BTCUSDT",
            side="BUY",
            qty=Decimal(1),
            signal="signal",
            exit_order=False,
            reference=Decimal(10),
            quote_started=time.monotonic() - (3 if scenario == "pre-wire" else 0),
            **quote_fields,
        )
    finally:
        await client.aclose()
    assert wire_calls == (["POST"] if scenario == "binance-rejection" else [])
    assert pilot.status(journal.rows)["uncertain"] == []


@pytest.mark.asyncio
async def test_algo_orders_block_entry():
    client = AsyncMock()
    journal = MemoryJournal()
    client.request.side_effect = [[], [{"algoId": 7}]]
    with pytest.raises(pilot.ReadinessError, match="open_orders_present"):
        await pilot.run_tick(
            client, journal, SimpleNamespace(fingerprint="account"), manage_only=False
        )
    assert [call.args[0] for call in client.request.await_args_list] == [
        "/fapi/v1/openOrders",
        "/fapi/v1/openAlgoOrders",
    ]


@pytest.mark.asyncio
async def test_due_exit_retries_after_terminal_zero_without_history(monkeypatch):
    entered = (dt.datetime.now(dt.UTC) - dt.timedelta(days=31)).isoformat()
    journal = MemoryJournal(
        {
            "claim:root": {
                "key": "root",
                "symbol": "BTCUSDT",
                "side": "BUY",
                "exit": False,
                "time": entered,
            },
            "outcome:root": {"qty": "1", "avg_price": "10", "overrun": False},
        }
    )
    client = AsyncMock()
    sent = []

    async def request(path, *, fields=None, confirm=False, **kwargs):
        if path.endswith(("openOrders", "openAlgoOrders")):
            return []
        if path.endswith("positionRisk"):
            return [{"symbol": "BTCUSDT", "positionAmt": "1", "positionSide": "BOTH"}]
        if path.endswith("exchangeInfo"):
            lot = {"filterType": "MARKET_LOT_SIZE", "stepSize": "1"}
            return {"symbols": [{"symbol": "BTCUSDT", "filters": [lot]}]}
        if confirm:
            sent.append(fields["newClientOrderId"])
            assert fields["reduceOnly"] == "true"
            return {}
        if path.endswith("/order"):
            return {
                "symbol": "BTCUSDT",
                "clientOrderId": fields["origClientOrderId"],
                "status": "EXPIRED",
                "origQty": "1",
                "executedQty": "0",
                "avgPrice": "0",
                "cumQuote": "0",
                "side": "SELL",
                "reduceOnly": True,
                "positionSide": "BOTH",
                "orderId": len(sent),
            }
        pytest.fail(f"Unexpected history request {path}")

    client.request.side_effect = request
    for _ in range(2):
        await pilot.run_tick(
            client, journal, SimpleNamespace(fingerprint="account"), manage_only=True
        )
    assert len(sent) == len(set(sent)) == 2
    assert pilot.status(journal.rows)["uncertain"] == []


@pytest.mark.asyncio
async def test_stop_seen_on_older_held_bar():
    now = dt.datetime.now(dt.UTC)
    bar = SimpleNamespace(
        close_ts=int((now - dt.timedelta(days=2)).timestamp() * 1000), close_text="8"
    )
    client = AsyncMock()
    assert await pilot.stop_touched(
        client,
        "BTCUSDT",
        held=Decimal(1),
        entry=Decimal(10),
        entered=now - dt.timedelta(days=3),
        now=now,
        decision=int(now.timestamp() * 1000),
        bars=(bar,),
    )
    client.request.assert_not_awaited()
