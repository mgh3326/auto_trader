"""Mock signal fan-out uses one signal and the existing execution boundaries."""

import asyncio
from argparse import Namespace
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

import pytest

from app.services.mock_signal_fanout import Signal
from scripts.mock_signal_fanout import fan_out, native_place, route_plan

REGULAR_KR = datetime(2026, 11, 27, 1, tzinfo=UTC)
SIGNAL = Signal(
    UUID("00000000-0000-0000-0000-000000000731"),
    "kr_equity",
    "regular",
    "000001",
    "buy",
    "synthetic-fixture",
    Decimal("12000"),
    REGULAR_KR,
)


def test_plan_keeps_out_of_scope_routes_in_shadow():
    assert route_plan(SIGNAL, "nh_mock", REGULAR_KR) == "eligible_for_native_checks"
    assert route_plan(SIGNAL, "kiwoom_mock_us", REGULAR_KR) == "unsupported_product"
    assert (
        route_plan(SIGNAL, "kis_mock", REGULAR_KR.replace(hour=10))
        == "outside_regular_session"
    )


def test_dry_run_does_not_open_write_session():
    output = asyncio.run(fan_out(None, SIGNAL, Namespace(confirm=False)))
    assert output["signal_id"] == SIGNAL.signal_id
    assert set(output["plan"]) == {
        "alpaca_paper",
        "alpaca_paper_crypto",
        "binance_spot_demo",
        "binance_futures_demo",
        "kiwoom_mock_kr",
        "kiwoom_mock_us",
        "kis_mock",
        "nh_mock",
    }


def test_nh_uses_existing_confirmed_entry_point(monkeypatch):
    from app.services.nhplug_mock import operations

    async def place_order(**kwargs):
        assert kwargs == {
            "symbol": SIGNAL.symbol,
            "side": SIGNAL.side,
            "quantity": 2,
            "price": 12000,
            "order_type": "limit",
            "idempotency_key": SIGNAL.signal_id.hex,
            "dry_run": False,
            "confirm": True,
        }
        return {"status": "uncertain", "ledger_row_id": 17}

    monkeypatch.setattr(operations, "place_order", place_order)
    result = asyncio.run(native_place("nh_mock", SIGNAL, 2, Decimal("12000")))
    assert result == {"status": "uncertain", "ledger_row_id": 17}


@pytest.mark.parametrize("closes_before_claim", [False, True])
def test_confirmed_signal_claim_prevents_second_dispatch(
    monkeypatch, closes_before_claim
):
    from contextlib import asynccontextmanager

    from app.core.config import settings
    from scripts import mock_signal_fanout as cli

    class Sessions:
        @asynccontextmanager
        async def begin(self):
            yield self

        __call__ = begin

        async def execute(self, statement, params):
            assert "pg_advisory_xact_lock" in str(statement)
            assert len(params["account_ref"]) == 64

    events = set()
    calls = []
    bind_calls = []
    route_checks = 0

    async def bind_confirmation(session, signal_id, quantity, price):
        assert signal_id == SIGNAL.signal_id
        terms = (quantity, price)
        if bind_calls and terms != bind_calls[0]:
            raise ValueError("confirmation terms differ")
        bind_calls.append(terms)

    def route_plan(signal, route, now):
        nonlocal route_checks
        if route != "kiwoom_mock_kr":
            return "unsupported_product"
        route_checks += 1
        if closes_before_claim and route_checks > 1:
            return "outside_regular_session"
        return "eligible_for_native_checks"

    async def append_event(
        session,
        signal_id,
        route,
        account_ref,
        phase,
        state,
        native_key=None,
        *,
        lookup_keys=None,
        reason_code=None,
    ):
        assert signal_id == SIGNAL.signal_id
        key = (route, account_ref, phase)
        if key in events:
            return False
        events.add(key)
        if phase == "claimed":
            assert bind_calls and len(lookup_keys) == 1
        if phase == "result":
            assert (state, native_key, reason_code) == ("accepted", "17", None)
        return True

    async def place(route, signal, quantity, price):
        assert signal == SIGNAL
        assert (quantity, price) == (2, Decimal("12000"))
        calls.append(route)
        return {"status": "accepted", "ledger_id": 17}

    async def project(session, signal_id):
        return {"signal_id": signal_id}

    monkeypatch.setattr(settings, "kiwoom_mock_enabled", True)
    monkeypatch.setattr(settings, "kiwoom_mock_account_no", "synthetic")
    monkeypatch.setattr(cli, "route_plan", route_plan)
    monkeypatch.setattr(cli, "bind_confirmation", bind_confirmation, raising=False)
    monkeypatch.setattr(cli, "append_event", append_event)
    monkeypatch.setattr(cli, "native_place", place)
    monkeypatch.setattr(cli, "project_signal", project)
    args = Namespace(confirm=True, quantity=2, price=Decimal("12000"))
    sessions = Sessions()
    asyncio.run(cli.fan_out(sessions, SIGNAL, args))
    asyncio.run(cli.fan_out(sessions, SIGNAL, args))
    with pytest.raises(ValueError, match="confirmation terms differ"):
        args.quantity = 20
        asyncio.run(cli.fan_out(sessions, SIGNAL, args))
    if closes_before_claim:
        assert not calls
        assert not any(phase == "claimed" for _, _, phase in events)
    else:
        assert calls == ["kiwoom_mock_kr"]


def test_kiwoom_us_submitted_requires_an_accepted_ledger_receipt():
    from scripts.mock_signal_fanout import dispatch_outcome

    submitted = {"status": "submitted", "ledger_status": "accepted"}
    assert dispatch_outcome("kiwoom_mock_us", submitted) == ("uncertain", None, None)
    assert dispatch_outcome("kiwoom_mock_us", {**submitted, "ledger_id": 17}) == (
        "accepted",
        "17",
        None,
    )


def test_nh_proven_no_send_retains_reason():
    from scripts.mock_signal_fanout import dispatch_outcome

    refusal = {
        "status": "rejected_before_send",
        "sent": False,
        "error": "stage2_not_ready",
    }
    assert dispatch_outcome("nh_mock", refusal) == (
        "not_submitted",
        None,
        "stage2_not_ready",
    )
    assert dispatch_outcome("nh_mock", {**refusal, "sent": None}) == (
        "uncertain",
        None,
        None,
    )


def test_kis_preview_refusal_is_proven_not_sent():
    from scripts.mock_signal_fanout import dispatch_outcome

    # 2026-12-02 shape: preview refused before any reservation, no ledger row.
    refusal = {
        "success": False,
        "error": (
            "Order preview failed: Buy price 197000.0 exceeds current price 195600.0"
        ),
        "source": "kis",
        "symbol": "005930",
        "instrument_type": "equity_kr",
    }
    assert dispatch_outcome("kis_mock", refusal) == (
        "not_submitted",
        None,
        "price_guard",
    )
    other = {**refusal, "error": "Order preview failed: quantity below minimum"}
    assert dispatch_outcome("kis_mock", other) == (
        "not_submitted",
        None,
        "preview_failed",
    )


def test_kis_preview_refusal_with_send_evidence_stays_uncertain():
    from scripts.mock_signal_fanout import dispatch_outcome

    refusal = {
        "success": False,
        "error": "Order preview failed: Buy price 1.0 exceeds current price 0.5",
        "ledger_id": 9,
    }
    assert dispatch_outcome("kis_mock", refusal) == ("uncertain", "9", None)
    # Free text outside the preview stage never becomes a proven refusal.
    broker = {"success": False, "error": "KIS rejected the order: 주문 불가"}
    assert dispatch_outcome("kis_mock", broker) == ("uncertain", None, None)


def test_kiwoom_handler_not_submitted_needs_its_proof():
    from scripts.mock_signal_fanout import dispatch_outcome

    proven = {
        "success": False,
        "status": "not_submitted",
        "reconcile_required": False,
        "error_code": "attribution_required",
    }
    assert dispatch_outcome("kiwoom_mock_kr", proven) == (
        "not_submitted",
        None,
        "attribution_required",
    )
    # An unknown error_code is not trusted as a reason.
    unknown = {**proven, "error_code": "sleeve budget exploded: 123"}
    assert dispatch_outcome("kiwoom_mock_kr", unknown) == (
        "not_submitted",
        None,
        "native_not_submitted",
    )
    # A replayed identity may have been sent earlier: reconcile stays required.
    replay = {**proven, "reconcile_required": True}
    assert dispatch_outcome("kiwoom_mock_kr", replay) == ("uncertain", None, None)
    no_status = {"success": False, "error_code": "attribution_required"}
    assert dispatch_outcome("kiwoom_mock_kr", no_status) == ("uncertain", None, None)


def test_accepted_and_rejected_outcomes_are_unchanged():
    from scripts.mock_signal_fanout import dispatch_outcome

    assert dispatch_outcome("kis_mock", {"status": "accepted", "ledger_id": 5}) == (
        "accepted",
        "5",
        None,
    )
    assert dispatch_outcome("kis_mock", {"status": "rejected", "ledger_id": 6}) == (
        "rejected",
        "6",
        None,
    )
    assert dispatch_outcome("kiwoom_mock_kr", {"status": "rejected"}) == (
        "rejected",
        None,
        None,
    )
    assert dispatch_outcome("kis_mock", {}) == ("uncertain", None, None)


def test_native_exception_before_send_is_recorded_uncertain(monkeypatch):
    from contextlib import asynccontextmanager

    from app.core.config import settings
    from scripts import mock_signal_fanout as cli

    class Sessions:
        @asynccontextmanager
        async def begin(self):
            yield self

        __call__ = begin

        async def execute(self, statement, params):
            return None

    results = []

    async def bind_confirmation(session, signal_id, quantity, price):
        return None

    def route_plan(signal, route, now):
        if route != "kiwoom_mock_kr":
            return "unsupported_product"
        return "eligible_for_native_checks"

    async def append_event(
        session,
        signal_id,
        route,
        account_ref,
        phase,
        state,
        native_key=None,
        *,
        lookup_keys=None,
        reason_code=None,
    ):
        if phase == "result":
            results.append((state, native_key, reason_code))
        return True

    async def place(route, signal, quantity, price):
        raise RuntimeError("connection reset after reservation")

    async def project(session, signal_id):
        return {"signal_id": signal_id}

    monkeypatch.setattr(settings, "kiwoom_mock_enabled", True)
    monkeypatch.setattr(settings, "kiwoom_mock_account_no", "synthetic")
    monkeypatch.setattr(cli, "route_plan", route_plan)
    monkeypatch.setattr(cli, "bind_confirmation", bind_confirmation)
    monkeypatch.setattr(cli, "append_event", append_event)
    monkeypatch.setattr(cli, "native_place", place)
    monkeypatch.setattr(cli, "project_signal", project)
    args = Namespace(confirm=True, quantity=2, price=Decimal("12000"))
    asyncio.run(cli.fan_out(Sessions(), SIGNAL, args))
    assert results == [("uncertain", None, None)]


def test_projection_preserves_quote_currencies(monkeypatch):
    from dataclasses import replace

    from app.services import mock_signal_fanout as service

    signal = replace(
        SIGNAL, product="crypto", symbol="BTCUSDT", reference_price=Decimal("10")
    )

    class Row(dict):
        __getattr__ = dict.__getitem__

    class Rows:
        def mappings(self):
            return [
                Row(
                    route="alpaca_paper_crypto",
                    account_ref="paper",
                    fill_price=Decimal("9"),
                ),
                Row(
                    route="binance_spot_demo",
                    account_ref="demo",
                    fill_price=Decimal("11"),
                ),
            ]

    class Session:
        async def execute(self, statement, params):
            assert params["signal_id"] == signal.signal_id
            return Rows()

    async def get_signal(session, signal_id):
        return signal

    monkeypatch.setattr(service, "get_signal", get_signal)
    projection = asyncio.run(service.project_signal(Session(), signal.signal_id))
    alpaca, binance = projection["accounts"]
    assert projection["reference_currency"] == "USDT"
    assert (alpaca["fill_currency"], alpaca["fill_price_delta"]) == ("USD", None)
    assert (binance["fill_currency"], binance["fill_price_delta"]) == (
        "USDT",
        Decimal("1"),
    )


def test_downgrade_emits_locked_checks_before_drop(monkeypatch):
    from pathlib import Path
    from runpy import run_path

    from alembic import op

    path = (
        Path(__file__).resolve().parents[2]
        / "alembic/versions/20261129_hk7314_mock_signal.py"
    )
    migration = run_path(str(path))
    statements = []
    monkeypatch.setattr(op, "execute", statements.append)
    monkeypatch.setattr(op, "drop_table", lambda table, **_: statements.append(table))
    migration["downgrade"]()
    lock, guard, *drops = statements
    assert "IN ACCESS EXCLUSIVE MODE" in lock
    assert "RAISE EXCEPTION" in guard
    assert all(f"SELECT FROM review.{table}" in guard for table in drops[:-1])


def test_claim_lookup_uses_native_kiwoom_order_terms():
    from app.services.kiwoom_mock_attribution import mint_correlation_id
    from scripts.mock_signal_fanout import native_lookup_keys

    native = mint_correlation_id(
        symbol=SIGNAL.symbol,
        side="buy",
        price=12000,
        quantity=2,
        kst_trade_day="2026-11-27",
        rung=SIGNAL.signal_id.hex,
    )
    assert native_lookup_keys(
        "kiwoom_mock_kr",
        SIGNAL,
        2,
        Decimal("12000.00"),
        REGULAR_KR,
    ) == [native]


def test_nh_mock_route_uses_the_shared_stage2_readiness(monkeypatch):
    from scripts.mock_signal_fanout import nh_mock_route_enabled

    monkeypatch.setenv("NHPLUG_MOCK_ENABLED", "true")
    assert nh_mock_route_enabled(True) is True
    assert nh_mock_route_enabled(False) is False
    # premise flags from the retired gate list have no effect
    for name in ("KEY", "TIME", "DB", "HOST", "VENDOR"):
        monkeypatch.setenv(f"NHPLUG_STAGE2_{name}_CONFIRMED", "false")
    assert nh_mock_route_enabled(True) is True
    monkeypatch.setenv("NHPLUG_MOCK_ENABLED", "TRUE")
    assert nh_mock_route_enabled(True) is False
