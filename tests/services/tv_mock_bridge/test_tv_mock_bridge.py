"""hk 7442 TV alert -> mock order bridge behavior tests (no DB, fake broker)."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from app.services import tv_mock_bridge as bridge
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
)

REPO_ROOT = Path(__file__).resolve().parents[3]
REGISTRY_PATH = REPO_ROOT / "config" / "tv_mock_bridge_registry.yaml"

FUTURES_ACCOUNT = "sha256:" + "a" * 64
SIGNAL_ID = "BINANCE:BTCUSDT.P|240|1700000000000|1"


def _alert(**overrides):
    defaults = {
        "signal_id": SIGNAL_ID,
        "strategy": "TREND-TSMOM",
        "strategy_version": "v1",
        "symbol": "BINANCE:BTCUSDT.P",
        "timeframe": "240",
        "bar_close": datetime(2026, 11, 29, tzinfo=UTC),
        "side": "SELL",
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
                "account_ref": FUTURES_ACCOUNT
                if overrides.get("venue", "binance_futures_demo")
                == "binance_futures_demo"
                else None,
                "symbols": {"BINANCE:BTCUSDT.P": "BTCUSDT"},
                "sides": {"SELL": "short"},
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
        row = self.rows[intent.client_order_id]
        for key, value in asdict(intent).items():
            actual = getattr(row, key)
            if key == "meta":
                assert all(actual.get(k) == v for k, v in value.items())
            elif actual != value:
                raise ValueError("client_order_id intent conflict")
        return row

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
    account_ref = FUTURES_ACCOUNT

    def __init__(self):
        self.client = SimpleNamespace(
            get_preparation_state=AsyncMock(
                return_value=SimpleNamespace(position_amt=Decimal(0))
            ),
            has_open_orders_for_preparation=AsyncMock(return_value=False),
        )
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
    monkeypatch.setenv("BINANCE_SPOT_DEMO_ENABLED", "true")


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
        registry=_registry(
            _route(
                venue=venue,
                sides={"SELL": "short" if venue == "binance_futures_demo" else "sell"},
            )
        ),
        recorder=recorder,
        broker=broker,
        alert=_alert(),
    )
    assert outcome["submitted"] is True
    assert outcome["status"] == "filled"
    assert broker.submissions == [client_order_id(SIGNAL_ID)]
    row = recorder.rows[client_order_id(SIGNAL_ID)]
    assert row.venue == venue
    assert row.side == ("short" if venue == "binance_futures_demo" else "sell")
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
@pytest.mark.parametrize("mismatch", [False, True])
async def test_alpaca_paper_route_sends_one_order(monkeypatch, mismatch):
    monkeypatch.setattr(
        bridge,
        "_equity_reference_price",
        AsyncMock(return_value=Decimal("100")),
        raising=False,
    )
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
                client_order_id="other" if mismatch else request.client_order_id,
                symbol=request.symbol,
                side=request.side,
                type=request.type,
                time_in_force=request.time_in_force,
                qty=request.qty,
                notional=request.notional,
                filled_at=None,
                status="filled",
                filled_qty=Decimal("1"),
                filled_avg_price=Decimal("100"),
            )

    broker = _UsBroker()
    alert = _alert(symbol="NASDAQ:AAPL", side="BUY")
    if mismatch:
        with pytest.raises(ValueError, match="broker order evidence mismatch"):
            await _run(registry=registry, recorder=recorder, broker=broker, alert=alert)
        assert recorder.rows[client_order_id(SIGNAL_ID)].status == "uncertain"
        return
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


def test_shipped_registry_has_no_default_route():
    registry = load_registry(REGISTRY_PATH)
    assert registry == {}
    assert plan_for_alert(_alert(side="SELL"), registry) is None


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
    assert plan.symbol == "BTCUSDT" and plan.side == "short"


@pytest.mark.parametrize(
    "overrides",
    [
        {"venue": "kis_live"},
        {"qty": Decimal("1"), "notional": Decimal("50")},
        {"qty": None, "notional": None},
        {"notional": Decimal(str(LOCKED_LIMITS["max_notional"] + 1))},
        {"max_orders": LOCKED_LIMITS["max_orders_per_strategy"] + 1},
        {"sides": {}},
        {"sides": {"BUY": "cover", "SELL": "sell"}},
        {"sides": {"BUY": "buy", "SELL": "short"}},
        {"venue": "alpaca_paper_crypto", "sides": {"BUY": "buy", "SELL": "short"}},
        {"venue": "binance_futures_demo", "sides": {"BUY": "buy", "SELL": "short"}},
        {"venue": "binance_futures_demo", "sides": {"BUY": "cover", "SELL": "short"}},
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


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("amount", "open_orders"), [(Decimal("-1"), False), (Decimal(0), True)]
)
async def test_futures_position_or_open_order_refuses_before_claim(
    monkeypatch, amount, open_orders
):
    _enabled(monkeypatch)
    recorder, broker = _Recorder(), _CryptoBroker()
    broker.client.get_preparation_state.return_value.position_amt = amount
    broker.client.has_open_orders_for_preparation.return_value = open_orders
    outcome = await _run(
        registry=_registry(), recorder=recorder, broker=broker, alert=_alert()
    )
    assert outcome["status"] == "futures_symbol_occupied"
    assert recorder.rows == {}
    assert broker.submissions == []


@pytest.mark.asyncio
async def test_futures_registry_account_mismatch_refuses_before_claim(monkeypatch):
    _enabled(monkeypatch)
    recorder, broker = _Recorder(), _CryptoBroker()
    broker.account_ref = "sha256:" + "b" * 64
    with pytest.raises(ValueError, match="registry account"):
        await _run(
            registry=_registry(), recorder=recorder, broker=broker, alert=_alert()
        )
    broker.client.get_preparation_state.assert_not_awaited()
    assert recorder.rows == {}
    assert broker.submissions == []


def test_futures_route_requires_registry_account():
    with pytest.raises(ValueError, match="explicit demo account"):
        _route(account_ref=None)


def _spot_route(**overrides):
    return _route(
        venue="binance_spot_demo", sides={"BUY": "buy", "SELL": "sell"}, **overrides
    )


@pytest.mark.asyncio
async def test_retry_unclaimed_notional_preserves_planned_quantity(monkeypatch):
    _enabled(monkeypatch)
    recorder, broker = _Recorder(), _CryptoBroker()
    broker.preflight = AsyncMock(side_effect=PreDispatchRefusal("temporary"))
    await _run(
        registry=_registry(_spot_route()),
        recorder=recorder,
        broker=broker,
        alert=_alert(),
    )
    broker.price = AsyncMock(return_value=Decimal("200"))
    broker.preflight.side_effect = None
    result = await _run(
        registry=_registry(_spot_route()),
        recorder=recorder,
        broker=broker,
        alert=_alert(),
    )
    assert result["submitted"] is True
    assert recorder.rows[client_order_id(SIGNAL_ID)].qty == Decimal("0.5")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("qty", "notional", "price"),
    [
        (Decimal("10"), None, Decimal("100")),
        (None, Decimal("50"), Decimal("0.001")),
    ],
)
async def test_resolved_size_caps_refuse_before_claim(
    monkeypatch, qty, notional, price
):
    _enabled(monkeypatch)
    recorder, broker = _Recorder(), _CryptoBroker()
    broker.price = AsyncMock(return_value=price)
    broker.rules = AsyncMock(
        return_value=MarketRules(Decimal("0.1"), Decimal("0.1"), Decimal("0.01"))
    )
    result = await _run(
        registry=_registry(_spot_route(qty=qty, notional=notional)),
        recorder=recorder,
        broker=broker,
        alert=_alert(),
    )
    assert result["status"] == "size_cap_exceeded"
    assert broker.submissions == []
    assert recorder.rows == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("account_matches", [True, False])
async def test_reconcile_fenced_order_uses_lookup_only(monkeypatch, account_matches):
    _enabled(monkeypatch)
    recorder, broker = _Recorder(), _CryptoBroker()
    broker.submit = AsyncMock(side_effect=TimeoutError)
    with pytest.raises(TimeoutError):
        await _run(
            registry=_registry(_spot_route()),
            recorder=recorder,
            broker=broker,
            alert=_alert(),
        )
    cid = client_order_id(SIGNAL_ID)
    assert recorder.rows[cid].status == "uncertain"
    broker.evidence = AsyncMock(
        return_value=FillEvidence(
            "lookup-order", "FILLED", Decimal("0.5"), Decimal("100"), True
        )
    )
    broker.aclose = AsyncMock()
    if not account_matches:
        broker.account_ref = "other-demo"
    build = AsyncMock(return_value=broker)
    monkeypatch.setattr(bridge, "build_broker", build)
    if account_matches:
        result = await bridge.reconcile_signal(SIGNAL_ID, recorder=recorder)
        assert result["status"] == "filled"
        assert recorder.rows[cid].broker_order_id == "lookup-order"
        broker.evidence.assert_awaited_once_with(recorder.rows[cid])
    else:
        with pytest.raises(ValueError, match="journal account"):
            await bridge.reconcile_signal(SIGNAL_ID, recorder=recorder)
        broker.evidence.assert_not_awaited()
        assert recorder.rows[cid].status == "uncertain"
    build.assert_awaited_once_with("binance_spot_demo", confirm=False, read_only=True)
    broker.submit.assert_awaited_once()


def test_cli_sanitizes_exceptions(monkeypatch, capsys):
    from scripts import tv_mock_bridge

    monkeypatch.setattr(
        "sys.argv", ["tv_mock_bridge", "run", "--confirm", "--signal-id", SIGNAL_ID]
    )
    monkeypatch.setattr(
        tv_mock_bridge,
        "_run",
        AsyncMock(side_effect=ValueError("https://mock.invalid/?signature=secret")),
    )
    with pytest.raises(SystemExit) as exc:
        tv_mock_bridge.main()
    assert exc.value.code == 1
    assert capsys.readouterr().err == "run failed (ValueError)\n"
