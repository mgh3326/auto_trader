from __future__ import annotations

import ast
import json
import sys
from contextlib import asynccontextmanager
from datetime import date, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from app.services import alpaca_paper_ledger_service as ledger_module
from app.services.brokers.alpaca.config import AlpacaPaperSettings
from app.services.brokers.alpaca.exceptions import AlpacaPaperEndpointError
from app.services.brokers.alpaca.schemas import Order
from app.services.orb_paper_order_ids import orb_client_order_id
from research.orb_replay.rules import Bar
from scripts import orb_paper_run as runner

pytestmark = pytest.mark.unit
DAY = date(2026, 11, 30)
START, EXIT = runner.session_window(DAY)
ENTRY_ID = orb_client_order_id(DAY, "QQQ", "entry")
EXIT_ID = orb_client_order_id(DAY, "QQQ", "exit")
VARIANT_FILE = (
    Path(__file__).parents[1] / "fixtures/orb_paper/variant.example-test-only.json"
)
BROKER_ID = "f6650367-c7c5-405a-b4f4-8637babb00ac"


@pytest.fixture
def variant():
    return runner.load_variant(VARIANT_FILE, "example-test-only")[0]


class Clock:
    def __init__(self):
        self.at = START

    def __call__(self):
        return self.at

    async def sleep(self, seconds):
        self.at += timedelta(seconds=seconds)


class Bars(runner.IexBars):
    def __init__(self, signal_minute):
        self.signal_minute = signal_minute

    async def closed(self, symbol, start, through):
        bars = []
        for minute in range((through - start) // runner.MINUTE):
            price = Decimal(101 if minute == self.signal_minute else 99)
            bars.append(
                Bar(
                    start + minute * runner.MINUTE,
                    price,
                    max(price, Decimal(100)),
                    Decimal(98),
                    price,
                    Decimal(20 if start.date() == DAY else 10),
                )
            )
        return bars


class SimulatedPaper:
    def __init__(self, clock, *, cancel_entry=False, timeout=False):
        self.clock = clock
        self.cancel_entry = cancel_entry
        self.timeout = timeout
        self.sent = []
        self.canceled = []
        self.lookups = []
        self.orders = {}

    async def get_clock(self):
        return SimpleNamespace(timestamp=self.clock(), is_open=True)

    async def get_position(self, symbol):
        return SimpleNamespace(
            symbol=symbol, side="long", qty=Decimal(2), qty_available=Decimal(2)
        )

    async def submit_order(self, request):
        at = self.clock()
        self.sent.append((at, request))
        if request.side == "buy" and self.timeout:
            raise TimeoutError("mock timeout")
        open_entry = request.side == "buy" and self.cancel_entry
        order = Order(
            id=BROKER_ID,
            symbol=request.symbol,
            client_order_id=request.client_order_id,
            side=request.side,
            type="market",
            time_in_force="day",
            submitted_at=at,
            status="new" if open_entry else "filled",
            filled_qty=Decimal(0 if open_entry else 2),
            filled_at=None if open_entry else at,
            filled_avg_price=None
            if open_entry
            else Decimal("101.25" if request.side == "buy" else "102.25"),
        )
        self.orders[request.client_order_id] = order
        return order

    async def get_order_by_client_order_id(self, cid):
        self.lookups.append(cid)
        return self.orders.get(cid)

    async def cancel_order(self, order_id):
        self.canceled.append((self.clock(), order_id))
        self.orders[ENTRY_ID] = self.orders[ENTRY_ID].model_copy(
            update={"status": "canceled"}
        )


class Ledger:
    def __init__(self):
        self.rows = {}
        self.metadata = {}
        self.events = []
        self.competing = []
        self.sell_source = None

    async def get_by_client_order_id(self, cid):
        return self.rows.get(cid)

    async def claim_submit(self, client_order_id, preview_payload, **kwargs):
        if client_order_id in self.rows:
            return SimpleNamespace(won=False, row=self.rows[client_order_id])
        row = SimpleNamespace(
            id=len(self.rows) + 1,
            broker_order_id=None,
            submitted_at=None,
            lifecycle_state="submitted",
            filled_qty=None,
            error_summary=None,
        )
        self.rows[client_order_id] = row
        self.metadata[client_order_id] = preview_payload
        return SimpleNamespace(won=True, row=row)

    async def acquire_sell_reservation_lock(self, **kwargs):
        self.events.append("lock")

    async def list_open_sells(self, *, for_update=False, **kwargs):
        self.events.append(("open", for_update))
        return self.competing

    async def reserve_sell_and_claim(self, client_order_id, preview_payload, **kwargs):
        self.sell_source = kwargs.get("orb_terminal_entry")
        if "source_client_order_id" in kwargs:
            preview_payload = {
                **preview_payload,
                "source_buy_client_order_id": kwargs["source_client_order_id"],
            }
        self.events.append("reserve")
        reserved = sum(getattr(row, "requested_qty", 0) for row in self.competing)
        if kwargs["requested_qty"] > min(
            kwargs["position_qty"] - reserved, kwargs["position_available"]
        ):
            return SimpleNamespace(won=False, row=None)
        return await self.claim_submit(client_order_id, preview_payload)

    async def record_status(self, client_order_id, order, **kwargs):
        self.events.append(("staged", kwargs["commit"]))
        self.competing = [
            row for row in self.competing if row.client_order_id != client_order_id
        ]
        return SimpleNamespace(applied=True)

    async def bind_orb_submit(self, client_order_id, *, broker_order_id, submitted_at):
        row = self.rows[client_order_id]
        row.broker_order_id = broker_order_id
        row.submitted_at = submitted_at
        return True

    async def reject_unbound_orb_submit(self, client_order_id, *, reason):
        row = self.rows[client_order_id]
        row.error_summary = reason
        row.lifecycle_state = "anomaly"
        row.filled_qty = Decimal(0)
        return True

    async def record_submit(
        self, client_order_id, order, *, lifecycle_state_override, **kwargs
    ):
        row = self.rows[client_order_id]
        row.lifecycle_state = lifecycle_state_override
        row.broker_order_id = order["id"]

    record_cancel = AsyncMock()


@pytest.fixture
def ledger(monkeypatch):
    ledger = Ledger()
    monkeypatch.setattr(ledger_module, "AlpacaPaperLedgerService", lambda _: ledger)
    return ledger


@asynccontextmanager
async def session():
    yield None


async def simulate(variant, clock, minute, orders=None, report=None, save=lambda: None):
    if report is None:
        report = {}
    rule = AsyncMock(return_value=True)
    await runner.run_symbol(
        DAY,
        "QQQ",
        variant,
        rule,
        Bars(minute),
        orders,
        report,
        {
            "signal_feed": "iex",
            "backtest_feed": "sip",
            "variant_sha256": sha256(VARIANT_FILE.read_bytes()).hexdigest(),
        },
        save,
        clock=clock,
        sleep=clock.sleep,
    )
    return report


def orders_for(broker, clock):
    orders = runner.PaperOrders(
        broker, session, enabled="true", confirm=True, clock=clock
    )
    orders.reconcile = AsyncMock()
    return orders


@pytest.mark.parametrize("enabled", [None, "false", "True", "1", " true"])
def test_gate_off_refuses_before_any_io(monkeypatch, enabled):
    if enabled is None:
        monkeypatch.delenv("ORB_PAPER_RUNNER_ENABLED", raising=False)
    else:
        monkeypatch.setenv("ORB_PAPER_RUNNER_ENABLED", enabled)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "orb_paper_run",
            "--symbols",
            "QQQ,NVDA",
            "--notional-usd",
            "1000",
            "--variant",
            "unread",
            "--confirm",
        ],
    )
    forbidden = Mock(
        side_effect=AssertionError("must exit before loading configuration")
    )
    monkeypatch.setattr(runner, "load_variant", forbidden)
    with pytest.raises(SystemExit, match="2"):
        runner.main()
    forbidden.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("confirm,dry_run", [(False, False), (True, True)])
async def test_dry_run_has_no_trading_connection(
    monkeypatch, tmp_path, variant, confirm, dry_run
):
    clock = Clock()
    monkeypatch.setattr(runner, "now", clock)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(runner, "xnys_sessions", lambda *_: [DAY])
    monkeypatch.setattr(runner, "load_credentials", lambda: ("test", "test"))
    broker = Mock(side_effect=AssertionError("dry run must never create a broker"))
    monkeypatch.setattr(runner, "_paper_broker", broker)
    monkeypatch.setitem(
        runner.SUPPORTED_RVOL_RULES, "test-double-only", AsyncMock(return_value=True)
    )
    run_symbol = AsyncMock()
    monkeypatch.setattr(runner, "run_symbol", run_symbol)
    variant = variant.model_copy(
        update={"example_only": False, "source_artifact_sha256": "a" * 64}
    )
    code = await runner._run(
        SimpleNamespace(confirm=confirm, dry_run=dry_run),
        variant,
        "digest",
        enabled="true",
    )
    assert code == 0
    broker.assert_not_called()
    assert run_symbol.await_count == 2
    assert all(call.args[5] is None for call in run_symbol.await_args_list)
    report = json.loads(
        (tmp_path / f"work/at-research/orb-paper/{DAY}.dry-run.json").read_bytes()
    )
    assert (
        report["signal_feed"],
        report["backtest_feed"],
        report["variant_sha256"],
    ) == ("iex", "sip", "digest")
    assert report["shadow_session_date"] == str(DAY)
    assert report["feeds"]["sip"]["session_pnl_usd"] is None
    assert report["feeds"]["sip"]["source_artifact_sha256"] == "a" * 64
    assert report["feeds"]["iex"]["symbols"]["QQQ"]["gross_paper_pnl_usd"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("minute", [5, 28])
async def test_market_entry_and_exit_use_shared_signal_and_record_evidence(
    variant, ledger, minute
):
    clock = Clock()
    broker = SimulatedPaper(clock)
    orders = orders_for(broker, clock)
    report = await simulate(variant, clock, minute, orders)
    buy, sell = broker.sent
    assert (buy[0], buy[1].side, buy[1].notional, buy[1].client_order_id) == (
        START + (minute + 1) * runner.MINUTE,
        "buy",
        Decimal(1000),
        ENTRY_ID,
    )
    assert (sell[0], sell[1].side, sell[1].qty, sell[1].client_order_id) == (
        EXIT,
        "sell",
        Decimal(2),
        EXIT_ID,
    )
    assert all(
        req.type == "market" and req.time_in_force == "day" for _, req in broker.sent
    )
    assert report["signal_bar_start"] == buy[0] - runner.MINUTE
    assert report["signal_known_at"] == buy[0]
    for leg, (at, _), row_id in zip(
        ("entry", "exit"), broker.sent, (1, 2), strict=True
    ):
        assert report[leg]["order_sent_at"] == at
        assert report[leg]["broker_submitted_at"] == at
        assert report[leg]["broker_filled_at"] == at
        assert report[leg]["broker_filled_avg_price"] == Decimal(
            "101.25" if leg == "entry" else "102.25"
        )
        assert report[leg]["journal_observed_at"] >= at
        assert report[leg]["ledger_row_id"] == row_id
    assert orders.reconcile.await_count == 2
    assert report["gross_paper_pnl_usd"] == "2.00"
    assert report["opening_rvol"]["feed"] == "iex"
    assert report["opening_rvol"]["day_opening_volume"] == "100"
    assert report["opening_rvol"]["baseline_mean_opening_volume"] == "50"
    assert len(report["opening_rvol"]["baseline_opening_volumes"]) == 14
    assert report["opening_rvol"]["rvol"] == "2"
    assert ledger.metadata[ENTRY_ID]["opening_rvol"] == report["opening_rvol"]
    assert ledger.metadata[EXIT_ID]["source_buy_client_order_id"] == ENTRY_ID
    assert ledger.metadata[ENTRY_ID]["signal_feed"] == "iex"
    assert (
        ledger.metadata[ENTRY_ID]["variant_sha256"]
        == sha256(VARIANT_FILE.read_bytes()).hexdigest()
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("minute", [None, 29])
async def test_no_signal_or_0959_signal_sends_nothing(variant, ledger, minute):
    clock = Clock()
    broker = SimulatedPaper(clock)
    report = await simulate(variant, clock, minute, orders_for(broker, clock))
    assert report["signal_status"] == "no_signal"
    assert broker.sent == []
    assert ledger.rows == {}


@pytest.mark.asyncio
async def test_unfilled_at_exit_is_canceled_and_recorded(variant, ledger):
    clock = Clock()
    broker = SimulatedPaper(clock, cancel_entry=True)
    report = await simulate(variant, clock, 28, orders_for(broker, clock))
    assert [request.client_order_id for _, request in broker.sent] == [ENTRY_ID]
    assert broker.canceled == [(EXIT, BROKER_ID)]
    assert report["entry"]["status"] == "not_filled"


@pytest.mark.asyncio
async def test_uncertain_buy_is_never_resent_even_after_restart(variant, ledger):
    clock = Clock()
    broker = SimulatedPaper(clock, timeout=True)
    orders = orders_for(broker, clock)
    report = await simulate(variant, clock, 28, orders)
    await simulate(variant, clock, 28, orders, report)
    assert [request.client_order_id for _, request in broker.sent] == [ENTRY_ID]
    assert len(broker.lookups) > 3 and set(broker.lookups) == {ENTRY_ID}
    assert broker.canceled == []
    assert report["entry"]["status"] == "uncertain"
    assert report["entry"]["next_check"]


def test_variant_hash_and_required_source_artifact(tmp_path):
    variant, digest = runner.load_variant(VARIANT_FILE, "example-test-only")
    assert digest == sha256(VARIANT_FILE.read_bytes()).hexdigest()
    path = tmp_path / "missing-source.json"
    path.write_text(variant.model_dump_json(exclude={"source_artifact_sha256"}))
    with pytest.raises(ValueError, match="source_artifact_sha256"):
        runner.load_variant(path, variant.name)
    assert orb_client_order_id(DAY, "NVDA", "entry") == "orbp-20261130-NVDA-entry"
    assert orb_client_order_id(DAY.replace(day=29), "QQQ", "entry") != ENTRY_ID


@pytest.mark.asyncio
async def test_example_and_unregistered_revision_refuse_without_network(
    monkeypatch, variant
):
    forbidden = Mock(
        side_effect=AssertionError("variant validation must precede network")
    )
    monkeypatch.setattr(runner, "_paper_broker", forbidden)
    args = SimpleNamespace(dry_run=False, confirm=True)
    with pytest.raises(runner.OrbRefusal, match="test-only"):
        await runner._run(args, variant, "digest", enabled="true")
    candidate = variant.model_copy(
        update={"example_only": False, "source_artifact_sha256": "a" * 64}
    )
    with pytest.raises(
        runner.OrbRefusal, match="shared RVOL rule revision is unavailable"
    ):
        await runner._run(args, candidate, "digest", enabled="true")
    forbidden.assert_not_called()


@pytest.mark.asyncio
async def test_data_requests_are_iex_only_and_exclude_open_bar():
    def respond(request):
        assert request.method == "GET"
        assert request.url.host == "data.alpaca.markets"
        assert request.url.params["feed"] == "iex"
        assert request.url.params["timeframe"] == "1Min"
        bars = [
            {
                "t": (START + offset * runner.MINUTE).isoformat(),
                "o": 100,
                "h": 101,
                "l": 99,
                "c": 100,
                "v": 25,
            }
            for offset in range(2)
        ]
        return httpx.Response(200, json={"bars": {"QQQ": bars}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        bars = await runner.IexBars(client).closed("QQQ", START, START + runner.MINUTE)
    assert [bar.start for bar in bars] == [START]


def test_runner_only_uses_iex_data_url_and_the_paper_broker(monkeypatch):
    source = ast.parse(Path(runner.__file__).read_text())
    assert not [
        node.value
        for node in ast.walk(source)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and "https://" in node.value
    ]
    broker_factory = next(
        node
        for node in source.body
        if isinstance(node, ast.FunctionDef) and node.name == "_paper_broker"
    )
    assert any(
        isinstance(node, ast.ImportFrom)
        and node.module == "app.services.brokers.alpaca.service"
        and any(name.name == "AlpacaPaperBrokerService" for name in node.names)
        for node in ast.walk(broker_factory)
    )
    monkeypatch.setattr(
        AlpacaPaperSettings,
        "from_app_settings",
        lambda: AlpacaPaperSettings(
            "mock", "mock", "https://api.alpaca.markets", "test", "test"
        ),
    )
    with pytest.raises(AlpacaPaperEndpointError):
        runner._paper_broker()


@pytest.mark.asyncio
async def test_iex_baseline_uses_latest_14_sessions_and_does_not_substitute(
    monkeypatch,
):
    sessions = [DAY - timedelta(days=offset) for offset in range(16, 0, -1)]
    monkeypatch.setattr(runner, "xnys_sessions", lambda *_: sessions)
    requested = []

    def respond(request):
        assert request.url.params["feed"] == "iex"
        assert request.url.params["symbols"] == "QQQ"
        start = runner.datetime.fromisoformat(request.url.params["start"]).astimezone(
            runner.ET
        )
        requested.append(start.date())
        bars = [
            {
                "t": (start + minute * runner.MINUTE).isoformat(),
                "o": 99,
                "h": 100,
                "l": 98,
                "c": 99,
                "v": 10,
            }
            for minute in range(5 if start.date() != sessions[-1] else 4)
        ]
        return httpx.Response(200, json={"bars": {"QQQ": bars}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(ValueError, match="incomplete opening volume"):
            await runner.IexBars(client).opening_baseline("QQQ", DAY)
    assert set(requested) == set(sessions[-14:])
    assert len(requested) == 14


@pytest.mark.asyncio
async def test_missing_iex_baseline_records_signal_but_blocks_entry(variant, ledger):
    clock = Clock()
    broker = SimulatedPaper(clock)
    orders = orders_for(broker, clock)
    bars = Bars(5)
    bars.opening_baseline = AsyncMock(
        side_effect=ValueError("incomplete opening volume")
    )
    rule = AsyncMock(return_value=True)
    report = {}
    await runner.run_symbol(
        DAY,
        "QQQ",
        variant,
        rule,
        bars,
        orders,
        report,
        {},
        lambda: None,
        clock=clock,
        sleep=clock.sleep,
    )
    assert report["signal_bar_start"] == START + 5 * runner.MINUTE
    assert report["signal_status"] == "rvol_unavailable"
    assert report["next_check"]
    assert broker.sent == []
    rule.assert_not_awaited()


@pytest.mark.asyncio
async def test_partial_entry_exits_only_its_terminal_quantity(variant, ledger):
    clock = Clock()
    broker = SimulatedPaper(clock, cancel_entry=True)
    base_cancel = broker.cancel_order

    async def cancel_with_partial(order_id):
        await base_cancel(order_id)
        broker.orders[ENTRY_ID] = broker.orders[ENTRY_ID].model_copy(
            update={
                "filled_qty": Decimal("0.75"),
                "filled_avg_price": Decimal("101.25"),
            }
        )

    broker.cancel_order = cancel_with_partial
    report = await simulate(variant, clock, 28, orders_for(broker, clock))
    assert broker.canceled == [(EXIT, BROKER_ID)]
    assert broker.sent[-1][1].qty == Decimal("0.75")
    assert report["entry"]["broker_filled_at"] is None
    assert "FILL activity" in report["entry"]["next_check"]
    assert (
        report["gross_paper_pnl_usd"] is None
    )  # The fake exit reports a mismatching fill.


@pytest.mark.asyncio
async def test_exit_reads_position_under_locked_sell_snapshot(variant, ledger):
    clock = Clock()
    broker = SimulatedPaper(clock)
    get_position = broker.get_position

    async def observed_position(symbol):
        ledger.events.append("position")
        return await get_position(symbol)

    broker.get_position = observed_position
    await simulate(variant, clock, 28, orders_for(broker, clock))
    assert ledger.events == ["lock", ("open", True), "position", "reserve"]


@pytest.mark.asyncio
async def test_exit_reserves_canonical_terminal_buy_capacity(variant, ledger):
    clock = Clock()
    broker = SimulatedPaper(clock)
    await simulate(variant, clock, 28, orders_for(broker, clock))
    assert ledger.metadata[EXIT_ID].get("source_buy_client_order_id") == ENTRY_ID
    assert ledger.sell_source.broker_order_id == BROKER_ID
    assert ledger.sell_source.filled_qty == Decimal(2)


@pytest.mark.asyncio
async def test_late_ack_does_not_downgrade_already_booked_fill(variant, ledger):
    clock = Clock()
    broker = SimulatedPaper(clock)
    submit = broker.submit_order

    async def concurrently_booked(request):
        order = await submit(request)
        if request.side == "buy":
            row = ledger.rows[ENTRY_ID]
            row.lifecycle_state = "filled"
            row.filled_qty = order.filled_qty
        return order

    broker.submit_order = concurrently_booked
    await simulate(variant, clock, 28, orders_for(broker, clock))
    row = ledger.rows[ENTRY_ID]
    assert row.lifecycle_state == "filled"
    assert row.filled_qty == Decimal(2)
    assert row.broker_order_id == BROKER_ID


@pytest.mark.asyncio
async def test_lost_post_ack_binds_order_and_timestamp_from_get(variant, ledger):
    clock = Clock()
    broker = SimulatedPaper(clock)
    submit = broker.submit_order

    async def lose_buy_ack(request):
        order = await submit(request)
        if request.side == "buy":
            raise TimeoutError("response was lost")
        return order

    broker.submit_order = lose_buy_ack
    await simulate(variant, clock, 28, orders_for(broker, clock))
    row = ledger.rows[ENTRY_ID]
    assert row.broker_order_id == BROKER_ID
    assert row.submitted_at == EXIT - runner.MINUTE
    assert sum(request.side == "buy" for _, request in broker.sent) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("no_order", [True, False])
async def test_exit_validation_rejection_releases_only_positive_no_order(
    variant, ledger, no_order
):
    from app.services.brokers.alpaca.exceptions import AlpacaPaperRequestError

    clock = Clock()
    broker = SimulatedPaper(clock)
    submit = broker.submit_order

    async def reject_exit(request):
        if request.side == "sell":
            broker.sent.append((clock(), request))
            message = (
                "requested asset is not fractionable"
                if no_order
                else "client_order_id must be unique"
            )
            raise AlpacaPaperRequestError(
                "HTTP 422: " + json.dumps({"code": 42210000, "message": message}),
                status_code=422,
            )
        return await submit(request)

    broker.submit_order = reject_exit
    report = await simulate(variant, clock, 28, orders_for(broker, clock))
    row = ledger.rows[EXIT_ID]
    assert row.lifecycle_state == ("anomaly" if no_order else "submitted")
    assert row.filled_qty == (Decimal(0) if no_order else None)
    assert report["exit"]["status"] == ("rejected" if no_order else "uncertain")
    if no_order:
        await simulate(variant, clock, 28, orders_for(broker, clock), report)
        assert report["exit"]["status"] == "rejected"
        assert sum(request.side == "sell" for _, request in broker.sent) == 1


@pytest.mark.asyncio
async def test_transient_first_exit_get_still_cancels_open_entry(variant, ledger):
    from app.services.brokers.alpaca.exceptions import AlpacaPaperRequestError

    clock = Clock()
    broker = SimulatedPaper(clock, cancel_entry=True)
    get_order = broker.get_order_by_client_order_id

    async def fail_once(cid):
        if clock() == EXIT and cid == ENTRY_ID and not broker.lookups:
            broker.lookups.append(cid)
            raise AlpacaPaperRequestError("HTTP 502", status_code=502)
        return await get_order(cid)

    broker.get_order_by_client_order_id = fail_once
    report = await simulate(variant, clock, 28, orders_for(broker, clock))
    assert broker.canceled == [(EXIT + timedelta(seconds=1), BROKER_ID)]
    assert report["entry"]["status"] == "not_filled"


@pytest.mark.asyncio
async def test_restart_retries_unacknowledged_cancel(variant, ledger):
    clock = Clock()
    broker = SimulatedPaper(clock, cancel_entry=True)
    cancel = broker.cancel_order

    async def lose_cancel_before_broker(order_id):
        raise TimeoutError("DELETE did not reach broker")

    broker.cancel_order = lose_cancel_before_broker
    orders = orders_for(broker, clock)
    report = await simulate(variant, clock, 28, orders)
    broker.cancel_order = cancel
    report = await simulate(variant, clock, 28, orders, report)
    assert len(broker.canceled) == 1
    assert report["entry"]["cancel_acknowledged_at"] == broker.canceled[0][0]
    assert report["entry"]["status"] == "not_filled"


@pytest.mark.asyncio
async def test_late_start_has_unevaluated_signal_window(variant, ledger):
    clock = Clock()
    clock.at = EXIT + timedelta(seconds=1)
    broker = SimulatedPaper(clock)
    report = await simulate(variant, clock, 28, orders_for(broker, clock))
    assert report["signal_status"] == "signal_window_not_evaluated"
    assert report["next_check"]
    assert broker.sent == []


@pytest.mark.asyncio
async def test_unreflected_competing_sell_fill_blocks_exit(variant, ledger):
    clock = Clock()
    broker = SimulatedPaper(clock)
    competing_id = "rob73-competing"
    ledger.competing.append(
        SimpleNamespace(
            client_order_id=competing_id,
            position_snapshot={
                "snapshot_kind": "sell_claim_baseline",
                "qty": "2",
                "qty_available": "2",
            },
        )
    )
    broker.orders[competing_id] = Order(
        id=BROKER_ID,
        client_order_id=competing_id,
        symbol="QQQ",
        side="sell",
        type="market",
        time_in_force="day",
        status="filled",
        filled_qty=Decimal(2),
        filled_avg_price=Decimal(100),
    )
    report = await simulate(variant, clock, 28, orders_for(broker, clock))
    assert [request.side for _, request in broker.sent] == ["buy"]
    assert report["exit"]["status"] == "position_unverified"


@pytest.mark.asyncio
async def test_reflected_competing_fill_releases_reservation_before_exit(
    variant, ledger
):
    clock = Clock()
    broker = SimulatedPaper(clock)
    competing_id = "rob73-competing"
    ledger.competing.append(
        SimpleNamespace(
            client_order_id=competing_id,
            requested_qty=Decimal(3),
            broker_order_id=BROKER_ID,
            position_snapshot={
                "snapshot_kind": "sell_claim_baseline",
                "qty": "5",
                "qty_available": "5",
            },
        )
    )
    broker.orders[competing_id] = Order(
        id=BROKER_ID,
        client_order_id=competing_id,
        symbol="QQQ",
        side="sell",
        type="market",
        time_in_force="day",
        status="filled",
        filled_qty=Decimal(3),
        filled_avg_price=Decimal(100),
    )
    await simulate(variant, clock, 28, orders_for(broker, clock))
    assert [request.side for _, request in broker.sent] == ["buy", "sell"]
    assert ledger.events[-2:] == [("staged", False), "reserve"]


@pytest.mark.asyncio
async def test_pre_send_report_failure_releases_claim_without_posting(variant, ledger):
    clock = Clock()
    broker = SimulatedPaper(clock)
    report = {}

    def save():
        if report.get("exit", {}).get("status") == "sending":
            raise OSError("disk full before POST")

    with pytest.raises(OSError, match="disk full"):
        await simulate(variant, clock, 28, orders_for(broker, clock), report, save)
    assert [request.side for _, request in broker.sent] == ["buy"]
    row = ledger.rows[EXIT_ID]
    assert row.lifecycle_state == "anomaly" and row.filled_qty == 0
    assert row.error_summary == "orb_pre_send_report_failed"
