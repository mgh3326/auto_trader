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
    monkeypatch.setattr(pilot, "EXPIRY", dt.datetime.now(dt.UTC) + dt.timedelta(days=1))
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
    client.request.side_effect = [[], [{"algoId": 7, "symbol": "ETHUSDT"}], [], {}]
    await pilot.run_pilot_once(
        client, journal, SimpleNamespace(fingerprint="account"), manage_only=False
    )
    assert [call.args[0] for call in client.request.await_args_list] == [
        "/fapi/v1/openOrders",
        "/fapi/v1/openAlgoOrders",
        "/fapi/v3/positionRisk",
        "/fapi/v1/exchangeInfo",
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
            lot = {"filterType": "LOT_SIZE", "stepSize": "1"}
            tick = {"filterType": "PRICE_FILTER", "tickSize": "0.01"}
            band = {
                "filterType": "PERCENT_PRICE",
                "multiplierUp": "2",
                "multiplierDown": "0.5",
            }
            return {"symbols": [{"symbol": "BTCUSDT", "filters": [lot, tick, band]}]}
        if path.endswith("premiumIndex"):
            return {
                "symbol": fields["symbol"],
                "time": time.time_ns() // 1_000_000,
                "markPrice": "10",
            }
        if path.endswith("bookTicker"):
            return {
                "symbol": "BTCUSDT",
                "time": time.time_ns() // 1_000_000,
                "bidPrice": "10",
            }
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
                "type": "LIMIT",
                "timeInForce": "IOC",
                "price": "9.98",
                "orderId": len(sent),
                "updateTime": 1795953600000,
            }
        pytest.fail(f"Unexpected history request {path}")

    client.request.side_effect = request
    for _ in range(2):
        await pilot.run_pilot_once(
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


@pytest.mark.asyncio
async def test_lease_loss_after_claim_never_posts():
    journal = MemoryJournal()
    journal.check.side_effect = [None, RuntimeError("lease lost")]
    client = AsyncMock()
    with pytest.raises(RuntimeError, match="journal_lease_lost"):
        await pilot.send(
            client,
            journal,
            "account",
            symbol="BTCUSDT",
            side="SELL",
            qty=Decimal(1),
            signal="exit",
            exit_order=True,
        )
    assert len(journal.rows) == 1
    client.request.assert_not_awaited()


@pytest.mark.asyncio
async def test_quote_stop_survives_earlier_gap():
    now = dt.datetime.now(dt.UTC)
    client = AsyncMock()

    async def request(path, **kwargs):
        if path.endswith("bookTicker"):
            return {
                "symbol": "BTCUSDT",
                "time": time.time_ns() // 1_000_000,
                "bidPrice": "8",
            }
        return []

    client.request.side_effect = request
    assert await pilot.stop_touched(
        client,
        "BTCUSDT",
        held=Decimal(1),
        entry=Decimal(10),
        entered=now - dt.timedelta(days=3),
        now=now,
        decision=int(now.timestamp() * 1000),
        bars=(),
    )


def held_events(*symbols, age=1):
    events = {}
    entered = (dt.datetime.now(dt.UTC) - dt.timedelta(days=age)).isoformat()
    for symbol in symbols:
        events[f"claim:{symbol}"] = {
            "key": symbol,
            "symbol": symbol,
            "side": "BUY",
            "exit": False,
            "time": entered,
        }
        events[f"outcome:{symbol}"] = {"qty": "1", "avg_price": "10", "overrun": False}
    return events


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario", ["history-no-entry", "history-stop", "foreign-algo-exit", "fair-exits"]
)
async def test_exit_management_keeps_reductions_available(monkeypatch, scenario):
    monkeypatch.setattr(pilot, "EXPIRY", dt.datetime.now(dt.UTC) + dt.timedelta(days=1))
    due = scenario in {"foreign-algo-exit", "fair-exits"}
    symbols = ("BTCUSDT", "XRPUSDT") if scenario == "fair-exits" else ("BTCUSDT",)
    journal = MemoryJournal(held_events(*symbols, age=31 if due else 1))
    client = AsyncMock()
    sent = []

    async def request(path, *, fields=None, confirm=False, **kwargs):
        if confirm:
            assert fields["reduceOnly"] == "true"
            sent.append(fields)
            return {}
        if path.endswith("openOrders"):
            return []
        if path.endswith("openAlgoOrders"):
            return (
                [{"symbol": "ETHUSDT", "algoId": 7}]
                if scenario == "foreign-algo-exit"
                else []
            )
        if path.endswith("positionRisk"):
            return [
                {"symbol": symbol, "positionAmt": "1", "positionSide": "BOTH"}
                for symbol in symbols
            ]
        if path.endswith("exchangeInfo"):
            lot = {"filterType": "LOT_SIZE", "stepSize": "1"}
            tick = {"filterType": "PRICE_FILTER", "tickSize": "0.01"}
            band = {
                "filterType": "PERCENT_PRICE",
                "multiplierUp": "2",
                "multiplierDown": "0.5",
            }
            return {
                "symbols": [
                    {"symbol": symbol, "filters": [lot, tick, band]}
                    for symbol in pilot.UNIVERSE
                ]
            }
        if path.endswith("klines"):
            assert fields["symbol"] == "BTCUSDT", (
                "Incomplete held assessment must block entry evaluation"
            )
            raise pilot.ReadinessError("historical_read_failed")
        if path.endswith("premiumIndex"):
            return {
                "symbol": fields["symbol"],
                "time": time.time_ns() // 1_000_000,
                "markPrice": "10",
            }
        if path.endswith("bookTicker"):
            return {
                "symbol": fields["symbol"],
                "time": time.time_ns() // 1_000_000,
                "bidPrice": "8" if scenario == "history-stop" else "10",
            }
        if path.endswith("/order"):
            return {
                "symbol": fields["symbol"],
                "clientOrderId": fields["origClientOrderId"],
                "status": "EXPIRED",
                "origQty": "1",
                "executedQty": "0",
                "avgPrice": "0",
                "cumQuote": "0",
                "side": "SELL",
                "reduceOnly": True,
                "positionSide": "BOTH",
                "type": "LIMIT",
                "timeInForce": "IOC",
                "price": "9.98" if scenario != "history-stop" else "7.99",
                "orderId": len(sent),
                "updateTime": 1795953600000,
            }
        pytest.fail(f"Unexpected request {path}")

    client.request.side_effect = request
    for _ in range(2 if scenario == "fair-exits" else 1):
        await pilot.run_pilot_once(
            client, journal, SimpleNamespace(fingerprint="account"), manage_only=False
        )
    expected = {
        "history-no-entry": [],
        "history-stop": ["BTCUSDT"],
        "foreign-algo-exit": ["BTCUSDT"],
        "fair-exits": ["BTCUSDT", "XRPUSDT"],
    }
    assert [order["symbol"] for order in sent] == expected[scenario]
    if not due:
        assert (
            pilot.status(journal.rows)["incomplete_assessments"][0]["symbol"]
            == "BTCUSDT"
        )


@pytest.mark.asyncio
async def test_receipt_survives_busy_reopen_and_process_restart(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager

    from pydantic import SecretStr

    tmp_path.chmod(0o700)
    monkeypatch.setattr(pilot, "EXPIRY", dt.datetime.now(dt.UTC) + dt.timedelta(days=1))
    journal = MemoryJournal()
    journal.check.side_effect = [None, None, RuntimeError("backend lost"), None]
    client = AsyncMock()
    monkeypatch.setattr(pilot, "ReadinessClient", lambda *_: client)
    fingerprint = "a" * 64
    settings = SimpleNamespace(
        key=SecretStr("test"),
        secret=SecretStr("test"),
        database_url=SecretStr("postgresql+asyncpg://never-used"),
        fingerprint=fingerprint,
        receipt_dir=tmp_path,
    )
    opens = 0

    @asynccontextmanager
    async def open_journal(*_):
        nonlocal opens
        opens += 1
        if opens == 2:
            raise RuntimeError("journal_busy")
        yield journal

    async def tick(client, journal, settings, *, manage_only, receipts):
        await pilot.send(
            client,
            journal,
            fingerprint,
            symbol="BTCUSDT",
            side="BUY",
            qty=Decimal(1),
            signal="entry",
            exit_order=False,
            reference=Decimal(10),
            limit_price=Decimal("10.02"),
            quote_started=time.monotonic(),
            quote_time_ms=time.time_ns() // 1_000_000,
            receipts=receipts,
        )

    monkeypatch.setattr(pilot, "open_journal", open_journal)
    monkeypatch.setattr(pilot, "run_pilot_once", tick)
    if "receipts" not in inspect.signature(pilot.send).parameters:

        async def old_tick(client, journal, settings, *, manage_only):
            await pilot.send(
                client,
                journal,
                fingerprint,
                symbol="BTCUSDT",
                side="BUY",
                qty=Decimal(1),
                signal="entry",
                exit_order=False,
                reference=Decimal(10),
                quote_started=time.monotonic(),
                quote_time_ms=time.time_ns() // 1_000_000,
            )

        journal.check.side_effect = [None, RuntimeError("backend lost")]
        monkeypatch.setattr(pilot, "run_pilot_once", old_tick)

    with pytest.raises(
        pilot.ReadinessError, match="refusal_receipt_pending:"
    ) as refused:
        await pilot.execute("run-once", settings)
    key = str(refused.value).split(":")[1]
    assert len(list(tmp_path.glob("*.json"))) == 1
    assert pilot.status(journal.rows)["uncertain"] == [key]
    assert f"dispatch:{key}" in journal.rows
    journal.check.side_effect = None
    await pilot.execute("reconcile", settings, key)
    await pilot.execute("reconcile", settings, key)
    assert pilot.status(journal.rows)["uncertain"] == []
    assert journal.rows[f"outcome:{key}"]["reason"] == "journal_lease_lost_before_post"
    assert not list(tmp_path.glob("*.json"))
    client.request.assert_not_awaited()


@pytest.mark.asyncio
async def test_receipt_requires_exact_claim_and_ambiguous_dispatch_stays_unresolved(
    tmp_path,
):
    tmp_path.chmod(0o700)
    receipts = pilot.Receipts(tmp_path, "a" * 64)
    key = "p4-" + "c" * 30
    claim = {"key": key, "phase": "reserved", "exit": False, "qty": "1"}
    journal = MemoryJournal(
        {f"claim:{key}": claim, f"dispatch:{key}": {"claim_key": key}}
    )
    await pilot.import_receipts(journal, receipts)
    assert pilot.status(journal.rows)["uncertain"] == [key]
    receipts.save({**claim, "qty": "2"}, "journal_lease_lost_before_post")
    assert await pilot.import_receipts(journal, receipts) == {
        key: "unbound_refusal_receipt"
    }
    assert pilot.status(journal.rows)["uncertain"] == [key]


@pytest.mark.parametrize(
    ("configured", "expected"),
    [(None, 2), ("1", 1), ("4", 4), ("0", None), ("5", None)],
)
def test_position_limit_can_only_lower_locked_max(monkeypatch, configured, expected):
    from pydantic import ValidationError

    monkeypatch.setenv("BINANCE_LIVE_API_KEY", "test")
    monkeypatch.setenv("BINANCE_LIVE_API_SECRET", "test")
    monkeypatch.setenv("BINANCE_USDM_LIVE_PILOT_ACCOUNT_FINGERPRINT", "a" * 64)
    key = "BINANCE_USDM_LIVE_PILOT_POSITION_LIMIT"
    if configured is None:
        monkeypatch.delenv(key, raising=False)
    else:
        monkeypatch.setenv(key, configured)
    if expected is None:
        with pytest.raises(ValidationError):
            pilot.PilotSettings(_env_file=None)
    else:
        assert pilot.PilotSettings(_env_file=None).position_limit == expected
    assert pilot.MAX_POSITIONS == 4


@pytest.mark.asyncio
@pytest.mark.parametrize(("side", "limit"), [("BUY", "100.19"), ("SELL", "99.80")])
async def test_limit_ioc_bounds_and_partial_evidence(monkeypatch, side, limit):
    monkeypatch.setenv("BINANCE_USDM_LIVE_PILOT_ENABLED", "true")
    sent = []
    journal = MemoryJournal()

    def wire(request):
        query = dict(request.url.params)
        if request.method == "POST":
            sent.append(query)
            return httpx.Response(200, json={})
        return httpx.Response(
            200,
            json={
                "symbol": "BTCUSDT",
                "clientOrderId": query["origClientOrderId"],
                "orderId": 1,
                "updateTime": 1795953600000,
                "status": "EXPIRED",
                "origQty": "1",
                "executedQty": "0.5",
                "avgPrice": "100",
                "cumQuote": "50",
                "side": side,
                "reduceOnly": True,
                "positionSide": "BOTH",
                "type": "LIMIT",
                "timeInForce": "IOC",
                "price": limit,
            },
        )

    client = pilot.ReadinessClient("key", "secret", transport=httpx.MockTransport(wire))
    try:
        price = Decimal("99.999")
        await pilot.send(
            client,
            journal,
            "account",
            symbol="BTCUSDT",
            side=side,
            qty=Decimal(1),
            signal="exit",
            exit_order=True,
            reference=price,
            limit_price=pilot.ioc_limit(side, price, Decimal("0.01")),
            quote_started=time.monotonic(),
            quote_time_ms=time.time_ns() // 1_000_000,
        )
    finally:
        await client.aclose()
    assert len(sent) == 1
    assert (
        sent[0]["type"],
        sent[0]["timeInForce"],
        sent[0]["price"],
        sent[0]["reduceOnly"],
    ) == (
        "LIMIT",
        "IOC",
        limit,
        "true",
    )
    assert journal.rows[f"outcome:{sent[0]['newClientOrderId']}"]["qty"] == "0.5"


@pytest.mark.asyncio
async def test_unmarked_reservation_closes_without_broker_and_kill_reports_marked_dispatch(
    tmp_path,
):
    tmp_path.chmod(0o700)
    receipts = pilot.Receipts(tmp_path, "a" * 64)
    reserved = "p4-" + "1" * 30
    dispatched = "p4-" + "2" * 30
    journal = MemoryJournal(
        {
            f"claim:{reserved}": {"key": reserved, "phase": "reserved", "exit": False},
            f"claim:{dispatched}": {
                "key": dispatched,
                "phase": "reserved",
                "exit": False,
            },
            f"dispatch:{dispatched}": {"claim_key": dispatched},
            "kill": {"killed": True},
        }
    )
    await pilot.import_receipts(journal, receipts)
    assert (
        journal.rows[f"outcome:{reserved}"]["reason"] == "reservation_never_dispatched"
    )
    result = pilot.status(journal.rows)
    assert result["kill_pending_entries"] == result["uncertain"] == [dispatched]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("position_limit", "global_killed", "new_symbols_evaluated"),
    [
        (1, False, False),
        (2, False, True),
        (2, True, False),
    ],
)
async def test_entry_gates_preserve_open_position_management(
    monkeypatch, position_limit, global_killed, new_symbols_evaluated
):
    monkeypatch.setattr(pilot, "EXPIRY", dt.datetime.now(dt.UTC) + dt.timedelta(days=1))
    journal = MemoryJournal(held_events("BTCUSDT"))
    client = AsyncMock()
    client.request.side_effect = [
        [],
        [],
        [
            {
                "symbol": "BTCUSDT",
                "positionAmt": "1",
                "positionSide": "BOTH",
            }
        ],
        {
            "symbols": [
                {
                    "symbol": symbol,
                    "filters": [
                        {"filterType": "LOT_SIZE", "stepSize": "1"},
                    ],
                }
                for symbol in sorted(pilot.UNIVERSE)
            ]
        },
    ]
    monkeypatch.setattr(
        pilot, "_global_entry_blocked", AsyncMock(return_value=global_killed)
    )
    evaluated = []

    async def bars(client, symbol, decision):
        evaluated.append(symbol)
        return tuple(
            SimpleNamespace(close_ts=value)
            for value in pilot.required_close_times(decision, pilot.SEAL_LOOKBACK_DAYS)
        )

    monkeypatch.setattr(pilot, "signal_bars", bars)
    monkeypatch.setattr(pilot, "momentum_sign", lambda *_, **__: None)
    monkeypatch.setattr(pilot, "realized_vol_annual", lambda *_, **__: None)
    monkeypatch.setattr(pilot, "stop_touched", AsyncMock(return_value=False))
    await pilot.run_pilot_once(
        client,
        journal,
        SimpleNamespace(fingerprint="account", position_limit=position_limit),
        manage_only=False,
    )
    assert "BTCUSDT" in evaluated
    assert (set(evaluated) != {"BTCUSDT"}) is new_symbols_evaluated


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("side", "reference", "expected"),
    [
        ("BUY", "105.00", "105.00"),
        ("SELL", "95.10", "95.00"),
    ],
)
async def test_ioc_intersects_exchange_mark_band(side, reference, expected):
    client = AsyncMock()
    client.request.return_value = {
        "symbol": "BTCUSDT",
        "markPrice": "100",
        "time": time.time_ns() // 1_000_000,
    }
    filters = {"PERCENT_PRICE": {"multiplierUp": "1.05", "multiplierDown": "0.95"}}
    bound = await pilot.exchange_price_bound(client, "BTCUSDT", side, filters)
    assert pilot.ioc_limit(side, Decimal(reference), Decimal("0.01"), bound) == Decimal(
        expected
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [-4016, -4024, None])
async def test_refusal_retained_when_receipt_volume_is_full(
    tmp_path, monkeypatch, code
):
    import errno

    tmp_path.chmod(0o700)
    receipts = pilot.Receipts(tmp_path, "a" * 64)
    if code is None:

        def disk_full(*_):
            raise OSError(errno.ENOSPC, "disk full")

        monkeypatch.setattr(receipts, "save", disk_full)
    monkeypatch.setenv("BINANCE_USDM_LIVE_PILOT_ENABLED", "true")
    requests = []

    def wire(request):
        requests.append(request.method)
        return httpx.Response(400, json={"code": code})

    client = pilot.ReadinessClient("test", "test", transport=httpx.MockTransport(wire))
    journal = MemoryJournal()
    try:
        await pilot.send(
            client,
            journal,
            "a" * 64,
            symbol="BTCUSDT",
            side="SELL",
            qty=Decimal(1),
            signal="exit",
            exit_order=True,
            reference=Decimal(10),
            limit_price=Decimal("9.99"),
            quote_started=time.monotonic() - (3 if code is None else 0),
            quote_time_ms=time.time_ns() // 1_000_000,
            receipts=receipts,
        )
    finally:
        await client.aclose()
    assert requests == ([] if code is None else ["POST"])
    assert not pilot.status(journal.rows)["uncertain"]
    (outcome,) = (
        value for key, value in journal.rows.items() if key.startswith("outcome:")
    )
    assert outcome["reason"] == (
        "entry_reference_stale" if code is None else f"binance_{code}"
    )


@pytest.mark.asyncio
async def test_due_exit_pre_wire_refusal_blocks_entry_scan(monkeypatch):
    monkeypatch.setattr(pilot, "EXPIRY", dt.datetime.now(dt.UTC) + dt.timedelta(days=1))
    journal = MemoryJournal(held_events("BTCUSDT", age=31))
    client = AsyncMock()
    client.request.side_effect = [
        [],
        [],
        [{"symbol": "BTCUSDT", "positionAmt": "1", "positionSide": "BOTH"}],
        {
            "symbols": [
                {
                    "symbol": "BTCUSDT",
                    "filters": [
                        {"filterType": "LOT_SIZE", "stepSize": "1"},
                        {"filterType": "PRICE_FILTER", "tickSize": "0.01"},
                    ],
                }
            ]
        },
    ]
    monkeypatch.setattr(
        pilot, "exchange_price_bound", AsyncMock(return_value=Decimal(5)), raising=False
    )
    monkeypatch.setattr(
        pilot, "execution_quote", AsyncMock(return_value=(Decimal(10), 1, 1))
    )
    send_mock = AsyncMock(return_value=False)
    monkeypatch.setattr(pilot, "send", send_mock)
    history = AsyncMock(
        side_effect=AssertionError("new entry reached after due exit refusal")
    )
    monkeypatch.setattr(pilot, "signal_bars", history)
    await pilot.run_pilot_once(
        client,
        journal,
        SimpleNamespace(fingerprint="account", position_limit=2),
        manage_only=False,
    )
    send_mock.assert_awaited_once()
    assert send_mock.await_args.kwargs["exit_order"] is True
    history.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "reason"),
    [
        ("connect-timeout", "connect_timeout_before_request"),
        ("connect-error", None),
        ("traced-connect-error", "connect_error_before_request"),
        ("read-timeout", None),
        ("write-timeout", None),
        ("pool-timeout", None),
        ("Service Unavailable.", "binance_503_failed"),
        (
            "Internal error; unable to process your request. Please try again.",
            "binance_503_failed",
        ),
        ("Unknown error, please check your request or try again later.", None),
        ("some other 503", None),
    ],
)
async def test_exact_pre_wire_and_binance_503_refusal(monkeypatch, scenario, reason):
    # https://developers.binance.com/docs/derivatives/usds-margined-futures/general-info
    monkeypatch.setenv("BINANCE_USDM_LIVE_PILOT_ENABLED", "true")
    journal = MemoryJournal()
    methods = []
    error_types = {
        "connect-timeout": httpx.ConnectTimeout,
        "connect-error": httpx.ConnectError,
        "traced-connect-error": httpx.ConnectError,
        "read-timeout": httpx.ReadTimeout,
        "write-timeout": httpx.WriteTimeout,
        "pool-timeout": httpx.PoolTimeout,
    }

    async def wire(request):
        methods.append(request.method)
        if request.method == "GET":
            return httpx.Response(400, json={"code": -2013})
        if scenario in error_types:
            if scenario == "traced-connect-error" and "trace" in request.extensions:
                await request.extensions["trace"]("connection.connect_tcp.failed", {})
            raise error_types[scenario]("fake", request=request)
        return httpx.Response(503, json={"msg": scenario})

    client = pilot.ReadinessClient("test", "test", transport=httpx.MockTransport(wire))
    try:
        await pilot.send(
            client,
            journal,
            "account",
            symbol="BTCUSDT",
            side="SELL",
            qty=Decimal(1),
            signal="exit",
            exit_order=True,
            reference=Decimal(10),
            limit_price=Decimal("9.99"),
            quote_started=time.monotonic(),
            quote_time_ms=time.time_ns() // 1_000_000,
        )
    finally:
        await client.aclose()
    results = [v["reason"] for k, v in journal.rows.items() if k.startswith("outcome:")]
    assert results == ([reason] if reason else [])
    assert methods == (["POST"] if reason else ["POST", "GET"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("advances_at", "present"), [("quote", False), ("scan", False), ("scan", True)]
)
async def test_stop_scan_accounts_for_minutes_closed_after_tick_start(
    monkeypatch, advances_at, present
):
    base = 1795953600000
    clock = [base + 59_000]

    async def read_wire(_client, path, **kwargs):
        if path.endswith("bookTicker"):
            if advances_at == "quote":
                clock[0] = base + 60_000
            return {"symbol": "BTCUSDT", "bidPrice": "10", "time": clock[0]}
        start = int(kwargs["startTime"])
        if advances_at == "scan":
            clock[0] = base + 60_000
        if start == base:
            return [[base, "10", "10", "8"]] if present else []
        return [[base - 60_000, "10", "10", "10"]]

    monkeypatch.setattr(pilot, "read", read_wire)
    monkeypatch.setattr(pilot.time, "time_ns", lambda: clock[0] * 1_000_000)
    args = {
        "held": Decimal(1),
        "entry": Decimal(10),
        "bars": (),
        "decision": base,
        "now": dt.datetime.fromtimestamp((base + 59_000) / 1000, dt.UTC),
        "entered": dt.datetime.fromtimestamp((base - 60_000) / 1000, dt.UTC),
    }
    if present:
        assert await pilot.stop_touched(AsyncMock(), "BTCUSDT", **args)
    else:
        with pytest.raises(pilot.ReadinessError, match="stop_assessment_incomplete"):
            await pilot.stop_touched(AsyncMock(), "BTCUSDT", **args)


@pytest.mark.asyncio
async def test_exit_intent_survives_readiness_failure(monkeypatch):
    journal = MemoryJournal(held_events("BTCUSDT", age=31))
    client = AsyncMock()
    client.request.side_effect = [
        [],
        [],
        [{"symbol": "BTCUSDT", "positionAmt": "1", "positionSide": "BOTH"}],
        {
            "symbols": [
                {
                    "symbol": "BTCUSDT",
                    "filters": [{"filterType": "LOT_SIZE", "stepSize": "1"}],
                }
            ]
        },
    ]
    client.check.side_effect = pilot.ReadinessError("readiness_failed")
    order = AsyncMock()
    monkeypatch.setattr(pilot, "send", order)
    with pytest.raises(pilot.ReadinessError, match="readiness_failed"):
        await pilot.run_pilot_once(
            client, journal, SimpleNamespace(fingerprint="account"), manage_only=True
        )
    assert journal.rows["exit_due:BTCUSDT"] == {"entry_key": "BTCUSDT"}
    order.assert_not_awaited()


def test_receipt_mode_is_private_under_restrictive_umask(tmp_path, monkeypatch):
    import os
    from pathlib import Path

    receipts = pilot.Receipts(tmp_path, "a" * 64)
    real_open = os.open

    def masked_open(path, flags, mode=0o777):
        if Path(path).suffix == ".tmp":
            mode &= ~0o277
        return real_open(path, flags, mode)

    monkeypatch.setattr(os, "open", masked_open)
    key = "p4-" + "b" * 30
    receipts.save({"key": key}, "journal_lease_lost_before_post")
    assert receipts.read(key)["key"] == key


@pytest.mark.asyncio
async def test_ack_queries_and_persists_terminal_observation(monkeypatch):
    import hashlib
    import json

    monkeypatch.setenv("BINANCE_USDM_LIVE_PILOT_ENABLED", "true")
    journal = MemoryJournal()
    calls = []
    observed = {}

    def wire(request):
        calls.append(request.method)
        if request.method == "POST":
            return httpx.Response(200, json={"status": "NEW"})
        observed.update(
            {
                "symbol": "BTCUSDT",
                "clientOrderId": request.url.params["origClientOrderId"],
                "status": "EXPIRED",
                "origQty": "1",
                "executedQty": "0",
                "avgPrice": "0",
                "cumQuote": "0",
                "side": "SELL",
                "reduceOnly": True,
                "positionSide": "BOTH",
                "orderId": 1,
                "updateTime": 1795953600000,
                "type": "LIMIT",
                "timeInForce": "IOC",
                "price": "9.99",
            }
        )
        return httpx.Response(200, json=observed)

    client = pilot.ReadinessClient("test", "test", transport=httpx.MockTransport(wire))
    try:
        await pilot.send(
            client,
            journal,
            "account",
            symbol="BTCUSDT",
            side="SELL",
            qty=Decimal(1),
            signal="exit",
            exit_order=True,
            reference=Decimal(10),
            limit_price=Decimal("9.99"),
            quote_started=time.monotonic(),
            quote_time_ms=time.time_ns() // 1_000_000,
        )
        key = observed["clientOrderId"]
        await pilot.recover_claim(client, journal, key)
    finally:
        await client.aclose()
    assert calls == ["POST", "GET"]
    outcome = journal.rows[f"outcome:{key}"]
    assert (outcome["status"], outcome["executedQty"], outcome["updateTime"]) == (
        "EXPIRED",
        "0",
        observed["updateTime"],
    )
    assert (
        outcome["response_sha256"]
        == hashlib.sha256(
            json.dumps(observed, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
    )


def test_runbook_documents_configured_journal_and_operator_review():
    from pathlib import Path

    root = Path(pilot.__file__).resolve().parents[1]
    runbook = (root / "docs/runbooks/binance-usdm-live-pilot.md").read_text()
    assert "configured PostgreSQL service from settings" in runbook
    assert "DATABASE_URL" not in runbook
    assert "operator review" in runbook


@pytest.mark.asyncio
async def test_bad_receipts_reported_without_blocking_reconcile(tmp_path, capsys):
    receipts = pilot.Receipts(tmp_path, "a" * 64)
    good = "p4-" + "1" * 30
    unbound = "p4-" + "2" * 30
    corrupt = "p4-" + "3" * 30
    conflicting = "p4-" + "4" * 30
    claims = {
        key: {"key": key, "phase": "reserved", "exit": False}
        for key in (good, conflicting)
    }
    journal = MemoryJournal(
        {
            **{f"claim:{key}": claim for key, claim in claims.items()},
            **{f"dispatch:{key}": {"claim_key": key} for key in claims},
            f"outcome:{conflicting}": {
                "qty": "1",
                "status": "FILLED",
                "overrun": False,
            },
        }
    )
    for claim in claims.values():
        receipts.save(claim, "journal_lease_lost_before_post")
    receipts.save({"key": unbound}, "journal_lease_lost_before_post")
    receipts.file(corrupt).write_text("{")
    receipts.file(corrupt).chmod(0o600)

    await pilot.import_and_report_receipts(journal, receipts)
    client = AsyncMock()
    await pilot.recover_claim(client, journal, good)
    client.request.assert_not_awaited()
    assert journal.rows[f"outcome:{good}"]["reason"] == "journal_lease_lost_before_post"
    assert journal.rows[f"outcome:{conflicting}"]["status"] == "FILLED"
    assert receipts.keys() == [unbound, corrupt, conflicting]
    warning = capsys.readouterr().err
    for reason in (
        "unbound_refusal_receipt",
        "invalid_refusal_receipt",
        "conflicting_refusal_evidence",
    ):
        assert reason in warning


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "code", "message", "settled"),
    [
        (503, -1008, "Request throttled by system-level protection.", True),
        (503, "-1008", "Request throttled by system-level protection.", False),
        (400, -1008, "Request throttled by system-level protection.", False),
        (
            503,
            -1008,
            "Unknown error, please check your request or try again later.",
            False,
        ),
    ],
)
async def test_exact_binance_overload_503_is_terminal(
    tmp_path, monkeypatch, status, code, message, settled
):
    # Binance USD-M § C, -1008: "Meaning: System overload; 100% failure."
    # https://developers.binance.com/docs/derivatives/usds-margined-futures/general-info#http-503-status-message-variants--handling
    monkeypatch.setenv("BINANCE_USDM_LIVE_PILOT_ENABLED", "true")
    journal = MemoryJournal()
    receipts = pilot.Receipts(tmp_path, "a" * 64)
    methods = []

    def wire(request):
        methods.append(request.method)
        if request.method == "GET":
            return httpx.Response(400, json={"code": -2013})
        return httpx.Response(status, json={"code": code, "msg": message})

    client = pilot.ReadinessClient("test", "test", transport=httpx.MockTransport(wire))
    try:
        await pilot.send(
            client,
            journal,
            "a" * 64,
            symbol="BTCUSDT",
            side="SELL",
            qty=Decimal(1),
            signal="exit",
            exit_order=True,
            reference=Decimal(10),
            limit_price=Decimal("9.99"),
            quote_started=time.monotonic(),
            quote_time_ms=time.time_ns() // 1_000_000,
            receipts=receipts,
        )
    finally:
        await client.aclose()
    outcomes = [
        row["reason"] for key, row in journal.rows.items() if key.startswith("outcome:")
    ]
    assert outcomes == (["binance_503_overload"] if settled else [])
    assert methods == (["POST"] if settled else ["POST", "GET"])


@pytest.mark.asyncio
async def test_p4_income_capture_records_unknown_on_truncated_day(monkeypatch):
    journal = MemoryJournal({})
    client = AsyncMock()
    client.request.return_value = [{}] * 1000
    now = dt.datetime(2026, 11, 30, 12, tzinfo=dt.UTC)
    await pilot._capture_pilot_costs(client, journal, now)
    row = journal.rows[f"income:{now.isoformat()}"]
    assert row["since"] == "2026-11-30T00:00:00+00:00"
    assert row["net_cost"] is None


@pytest.mark.asyncio
async def test_p4_fill_is_durable_before_income_read(monkeypatch):
    journal = MemoryJournal({})
    client = AsyncMock()
    monkeypatch.setattr(pilot, "Journal", MemoryJournal)
    monkeypatch.setattr(pilot, "terminal_evidence", lambda claim, result: {"qty": "1"})

    async def costs(client, now, journal):
        assert journal.rows["outcome:entry"]["qty"] == "1"
        return {"net_cost": "-1"}

    monkeypatch.setattr(pilot, "_pilot_cost_evidence", costs)
    assert await pilot.settle(client, journal, {"key": "entry", "symbol": "BTCUSDT"})
    assert any(key.startswith("income:") for key in journal.rows)


@pytest.mark.asyncio
async def test_p4_income_refresh_reuses_completed_days(monkeypatch):
    journal = MemoryJournal({})
    read = AsyncMock(return_value=Decimal("-1"))
    monkeypatch.setattr(pilot, "_income_between", read)
    now = dt.datetime(2026, 12, 2, 12, tzinfo=dt.UTC)
    await pilot._capture_pilot_costs(None, journal, now)
    assert read.await_count == 3
    read.reset_mock()
    await pilot._capture_pilot_costs(None, journal, now + dt.timedelta(minutes=1))
    assert read.await_count == 1
    assert (
        journal.rows[f"income:{(now + dt.timedelta(minutes=1)).isoformat()}"][
            "net_cost"
        ]
        == "-3"
    )


@pytest.mark.asyncio
async def test_p4_income_write_failure_recovers_healthy_lease(monkeypatch):
    journal = MemoryJournal({})
    journal.connection = SimpleNamespace(rollback=AsyncMock())
    journal.check = AsyncMock()
    journal.append = AsyncMock(side_effect=RuntimeError("income insert failed"))
    monkeypatch.setattr(
        pilot, "_pilot_cost_evidence", AsyncMock(return_value={"net_cost": "-1"})
    )
    assert not await pilot._capture_pilot_costs(None, journal, dt.datetime.now(dt.UTC))
    journal.connection.rollback.assert_awaited_once()
    journal.check.assert_awaited_once()
