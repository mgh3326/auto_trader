"""hk 7442 TV alert -> mock order bridge behavior tests (no DB, fake broker)."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from app.services.mock_strategy.crypto_brokers import (
    FillEvidence,
    PreDispatchRefusal,
)
from app.services.mock_strategy.crypto_orders import MarketRules
from app.services.tv_mock_bridge import (
    GATE_ENV,
    LOCKED_LIMITS,
    StrategyRoute,
    client_order_id,
    load_registry,
    plan_for_alert,
    run_signal,
    strategy_id,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
REGISTRY_PATH = REPO_ROOT / "config" / "tv_mock_bridge_registry.yaml"

SIGNAL_ID = "BINANCE:BTCUSDT.P|240|1700000000000|1"


def _alert(**overrides):
    defaults = {
        "signal_id": SIGNAL_ID,
        "strategy": "TREND-TSMOM",
        "strategy_version": "v1",
        "symbol": "BINANCE:BTCUSDT.P",
        "timeframe": "240",
        "bar_close": datetime(2026, 11, 29, tzinfo=UTC),
        "side": "BUY",
        "price": Decimal("91000.5"),
        "alert_fired_at": datetime(2026, 11, 29, tzinfo=UTC),
    }
    return SimpleNamespace(**{**defaults, **overrides})


def _route(**overrides):
    return StrategyRoute(
        **{
            **{
                "strategy": "TREND-TSMOM",
                "strategy_version": "v1",
                "venue": "binance_futures_demo",
                "symbols": {"BINANCE:BTCUSDT.P": "BTCUSDT"},
                "sides": {"BUY": "buy", "SELL": "short"},
                "notional": Decimal("50"),
                "max_orders": 5,
            },
            **overrides,
        }
    )


def _registry(route=None):
    route = route or _route()
    return {(route.strategy, route.strategy_version): route}


class _Scalars:
    def __init__(self, row):
        self._row = row

    def one_or_none(self):
        return self._row


class _Session:
    def __init__(self, alert):
        self._alert = alert

    async def scalars(self, _statement):
        return _Scalars(self._alert)


def _session_factory(alert):
    @asynccontextmanager
    async def sessions():
        yield _Session(alert)

    return sessions


class _Recorder:
    def __init__(self):
        self.rows = {}
        self._account_lock = asyncio.Lock()

    @asynccontextmanager
    async def account_lock(self, *, venue, account_ref):
        async with self._account_lock:
            yield

    async def record(self, intent):
        if intent.client_order_id not in self.rows:
            self.rows[intent.client_order_id] = SimpleNamespace(
                **asdict(intent),
                status="planned",
                broker_order_id=None,
                opened_at=None,
            )
        return self.rows[intent.client_order_id]

    async def get(self, cid):
        return self.rows.get(cid)

    async def claim(self, cid):
        row = self.rows[cid]
        if row.status != "planned":
            return False
        row.status = "sending"
        return True

    async def update(self, cid, **kwargs):
        row = self.rows[cid]
        meta = kwargs.pop("meta", {})
        row.meta.update(meta)
        for key, value in kwargs.items():
            if value is not None:
                setattr(row, key, value)
        return row

    async def list_orders(self, *, venue, account_ref=None, strategy_id=None):
        rows = [
            row
            for row in self.rows.values()
            if row.venue == venue
            and (account_ref is None or row.account_ref == account_ref)
            and (strategy_id is None or row.strategy_id == strategy_id)
        ]
        await asyncio.sleep(0)
        return rows


class _CryptoBroker:
    account_ref = "fake-demo-account"

    def __init__(self):
        self.submissions = []
        self.fail = False

    async def rules(self, symbol):
        return MarketRules(Decimal("0.001"), Decimal("0.001"), Decimal("5"))

    async def price(self, symbol):
        return Decimal("100")

    async def preflight(self, order, *, confirm):
        assert confirm is True

    async def submit(self, order, *, confirm):
        assert confirm is True
        assert order.status == "sending"
        self.submissions.append(order.client_order_id)
        if self.fail:
            raise TimeoutError("fake timeout after potential send")
        return FillEvidence(
            "broker-" + order.client_order_id,
            "FILLED",
            order.qty,
            Decimal("100"),
            True,
        )


def _enabled(monkeypatch):
    monkeypatch.setenv(GATE_ENV, "true")
    monkeypatch.setenv("MOCK_STRATEGY_ENABLED", "true")
    monkeypatch.setenv("BINANCE_FUTURES_DEMO_ENABLED", "true")


def _run(signal_id=SIGNAL_ID, *, registry, recorder, broker, alert, confirm=True):
    return run_signal(
        signal_id,
        registry=registry,
        recorder=recorder,
        broker=broker,
        session_factory=_session_factory(alert),
        confirm=confirm,
    )


@pytest.mark.asyncio
async def test_gate_off_refuses_before_db(monkeypatch):
    monkeypatch.delenv(GATE_ENV, raising=False)
    recorder, broker = _Recorder(), _CryptoBroker()
    with pytest.raises(ValueError, match=GATE_ENV):
        await _run(
            registry=_registry(),
            recorder=recorder,
            broker=broker,
            alert=_alert(),
        )
    assert recorder.rows == {}
    assert broker.submissions == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("gate", "confirm", "message"),
    [
        ("TRUE", True, GATE_ENV),
        ("true", False, "confirm=True required"),
    ],
)
async def test_run_gates_refuse_before_db(monkeypatch, gate, confirm, message):
    monkeypatch.setenv(GATE_ENV, gate)

    def unavailable():
        pytest.fail("database must not be opened")

    with pytest.raises(ValueError, match=message):
        await run_signal(
            SIGNAL_ID,
            registry={},
            recorder=object(),
            session_factory=unavailable,
            confirm=confirm,
        )


@pytest.mark.asyncio
async def test_unknown_signal_is_record_only(monkeypatch):
    _enabled(monkeypatch)
    outcome = await _run(
        registry=_registry(),
        recorder=_Recorder(),
        broker=_CryptoBroker(),
        alert=None,
    )
    assert outcome["status"] == "unknown_signal"
    assert outcome["submitted"] is False


@pytest.mark.asyncio
async def test_unregistered_strategy_is_record_only(monkeypatch):
    _enabled(monkeypatch)
    recorder, broker = _Recorder(), _CryptoBroker()
    outcome = await _run(
        registry=_registry(),
        recorder=recorder,
        broker=broker,
        alert=_alert(strategy="OTHER"),
    )
    assert outcome["status"] == "unregistered"
    assert recorder.rows == {}


@pytest.mark.asyncio
async def test_unmapped_symbol_is_record_only(monkeypatch):
    _enabled(monkeypatch)
    recorder, broker = _Recorder(), _CryptoBroker()
    outcome = await _run(
        registry=_registry(),
        recorder=recorder,
        broker=broker,
        alert=_alert(symbol="BINANCE:ETHUSDT.P"),
    )
    assert outcome["status"] == "unregistered"
    assert recorder.rows == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("venue", ["binance_futures_demo", "binance_spot_demo"])
async def test_registered_alert_sends_one_demo_order(monkeypatch, venue):
    _enabled(monkeypatch)
    recorder, broker = _Recorder(), _CryptoBroker()
    monkeypatch.setenv("BINANCE_SPOT_DEMO_ENABLED", "true")
    outcome = await _run(
        registry=_registry(_route(venue=venue)),
        recorder=recorder,
        broker=broker,
        alert=_alert(),
    )
    assert outcome["submitted"] is True
    assert outcome["status"] == "filled"
    assert broker.submissions == [client_order_id(SIGNAL_ID)]
    row = recorder.rows[client_order_id(SIGNAL_ID)]
    assert row.venue == venue
    assert row.side == "buy"
    assert row.symbol == "BTCUSDT"
    assert row.qty == Decimal("0.5")  # 50 USDT / 100 price, floored to step
    assert row.status == "filled"
    assert row.meta["signal_id"] == SIGNAL_ID


@pytest.mark.asyncio
async def test_replayed_alert_never_sends_twice(monkeypatch):
    _enabled(monkeypatch)
    recorder, broker = _Recorder(), _CryptoBroker()
    kwargs = {
        "registry": _registry(),
        "recorder": recorder,
        "broker": broker,
        "alert": _alert(),
    }
    first = await _run(**kwargs)
    second = await _run(**kwargs)
    assert first["submitted"] is True
    assert second["status"] == "replayed"
    assert second["submitted"] is False
    assert broker.submissions == [client_order_id(SIGNAL_ID)]


@pytest.mark.asyncio
async def test_uncertain_leg_is_never_resent(monkeypatch):
    _enabled(monkeypatch)
    recorder, broker = _Recorder(), _CryptoBroker()
    broker.fail = True
    kwargs = {
        "registry": _registry(),
        "recorder": recorder,
        "broker": broker,
        "alert": _alert(),
    }
    with pytest.raises(TimeoutError):
        await _run(**kwargs)
    assert recorder.rows[client_order_id(SIGNAL_ID)].status == "uncertain"
    broker.fail = False
    second = await _run(**kwargs)
    assert second["status"] == "replayed"
    assert second["submitted"] is False
    assert len(broker.submissions) == 1


@pytest.mark.asyncio
async def test_preflight_refusal_leaves_no_send(monkeypatch):
    _enabled(monkeypatch)

    class Refusing(_CryptoBroker):
        async def preflight(self, order, *, confirm):
            raise PreDispatchRefusal("fake_refusal")

    recorder, broker = _Recorder(), Refusing()
    outcome = await _run(
        registry=_registry(),
        recorder=recorder,
        broker=broker,
        alert=_alert(),
    )
    assert outcome["status"] == "preflight_refused"
    assert outcome["submitted"] is False
    assert outcome["reason_class"] == "fake_refusal"
    assert broker.submissions == []


@pytest.mark.asyncio
async def test_strategy_order_cap(monkeypatch):
    _enabled(monkeypatch)
    route = _route(max_orders=1)
    registry = _registry(route)
    recorder, broker = _Recorder(), _CryptoBroker()
    first = await _run(
        registry=registry, recorder=recorder, broker=broker, alert=_alert()
    )
    assert first["submitted"] is True
    second = await _run(
        "OTHER-SIGNAL",
        registry=registry,
        recorder=recorder,
        broker=broker,
        alert=_alert(signal_id="OTHER-SIGNAL"),
    )
    assert second["status"] == "cap_reached"
    assert second["submitted"] is False
    assert len(broker.submissions) == 1


@pytest.mark.asyncio
async def test_concurrent_alerts_share_strategy_cap(monkeypatch):
    _enabled(monkeypatch)
    registry = _registry(_route(max_orders=1))
    recorder, broker = _Recorder(), _CryptoBroker()
    outcomes = await asyncio.gather(
        *(
            _run(
                signal_id,
                registry=registry,
                recorder=recorder,
                broker=broker,
                alert=_alert(signal_id=signal_id),
            )
            for signal_id in (SIGNAL_ID, "OTHER-SIGNAL")
        )
    )
    assert sum(outcome["submitted"] for outcome in outcomes) == 1
    assert any(outcome["status"] == "cap_reached" for outcome in outcomes)
    assert len(broker.submissions) == len(recorder.rows) == 1


@pytest.mark.asyncio
async def test_alpaca_paper_route_sends_one_order(monkeypatch):
    _enabled(monkeypatch)
    route = _route(
        venue="alpaca_paper",
        symbols={"NASDAQ:AAPL": "AAPL"},
        sides={"BUY": "buy", "SELL": "sell"},
        notional=None,
        qty=Decimal("1"),
    )
    registry = _registry(route)
    recorder = _Recorder()

    class _UsBroker:
        account_ref = "alpaca_paper:abc"
        submissions = []

        async def prepare(self, request, *, side, asof, confirm):
            assert confirm is True

        async def submit(self, request, *, side, asof, confirm):
            assert confirm is True
            self.submissions.append(request)
            return SimpleNamespace(
                id="alpaca-1",
                status="filled",
                filled_qty=Decimal("1"),
                filled_avg_price=Decimal("100"),
            )

    broker = _UsBroker()
    alert = _alert(symbol="NASDAQ:AAPL")
    outcome = await _run(
        registry=registry,
        recorder=recorder,
        broker=broker,
        alert=alert,
    )
    assert outcome["submitted"] is True
    assert outcome["status"] == "filled"
    request = broker.submissions[0]
    assert request.symbol == "AAPL"
    assert request.qty == Decimal("1")
    assert request.notional is None
    assert request.client_order_id == client_order_id(SIGNAL_ID)
    assert request.type == "market"
    assert request.time_in_force == "day"
    replay = await _run(
        registry=registry, recorder=recorder, broker=broker, alert=alert
    )
    assert replay["status"] == "replayed"
    assert len(broker.submissions) == 1


def test_shipped_registry_file_loads_and_is_within_locked_limits():
    registry = load_registry(REGISTRY_PATH)
    assert registry, "shipped registry should register at least one strategy"
    for (strategy, version), route in registry.items():
        assert route.venue in {
            "alpaca_paper",
            "alpaca_paper_crypto",
            "binance_spot_demo",
            "binance_futures_demo",
        }
        assert route.max_orders <= LOCKED_LIMITS["max_orders_per_strategy"]
        if route.notional is not None:
            assert route.notional <= LOCKED_LIMITS["max_notional"]
        if route.qty is not None:
            assert route.qty <= LOCKED_LIMITS["max_qty"]
        assert strategy_id(route) == f"tvmb.{strategy}.{version}"


def test_client_order_id_is_deterministic_and_bounded():
    cid = client_order_id(SIGNAL_ID)
    assert cid == client_order_id(SIGNAL_ID)
    assert cid != client_order_id("other")
    assert cid.startswith("tvmb-") and len(cid) <= 128


def test_plan_for_alert_unregistered_and_unmapped():
    route = _route()
    registry = _registry(route)
    assert plan_for_alert(_alert(strategy="X"), registry) is None
    assert plan_for_alert(_alert(symbol="X:Y"), registry) is None
    assert plan_for_alert(_alert(side="HOLD"), registry) is None
    plan = plan_for_alert(_alert(), registry)
    assert plan is not None
    assert plan.symbol == "BTCUSDT" and plan.side == "buy"


@pytest.mark.parametrize(
    "overrides",
    [
        {"venue": "kis_live"},
        {"qty": Decimal("1"), "notional": Decimal("50")},
        {"qty": None, "notional": None},
        {"notional": Decimal(str(LOCKED_LIMITS["max_notional"] + 1))},
        {"max_orders": LOCKED_LIMITS["max_orders_per_strategy"] + 1},
        {"sides": {"BUY": "buy"}},
        {"sides": {"BUY": "buy", "SELL": "bogus"}},
    ],
)
def test_route_validation_rejects_bad_entries(overrides):
    base = {
        "strategy": "S",
        "strategy_version": "v",
        "venue": "binance_spot_demo",
        "symbols": {"A:B": "B"},
        "sides": {"BUY": "buy", "SELL": "sell"},
        "notional": Decimal("10"),
        "max_orders": 3,
    }
    base.update(overrides)
    if overrides.get("qty", "keep") is None:
        base.pop("qty", None)
        base.pop("notional", None)
    with pytest.raises(ValueError):
        StrategyRoute(**base)


def test_registry_document_rejects_unknown_keys_and_duplicates(tmp_path):
    bad = tmp_path / "bad.yaml"
    bad.write_text(yaml.safe_dump({"version": 1, "strategies": [], "surprise": True}))
    with pytest.raises(ValueError):
        load_registry(bad)
    dup = tmp_path / "dup.yaml"
    entry = {
        "strategy": "S",
        "strategy_version": "v",
        "venue": "binance_spot_demo",
        "symbols": {"A:B": "B"},
        "sides": {"BUY": "buy", "SELL": "sell"},
        "notional": "10",
        "max_orders": 3,
    }
    dup.write_text(yaml.safe_dump({"version": 1, "strategies": [entry, entry]}))
    with pytest.raises(ValueError, match="duplicate"):
        load_registry(dup)
