"""Mock signal fan-out uses one signal and the existing execution boundaries."""

import asyncio
from argparse import Namespace
from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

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


def test_confirmed_signal_claim_prevents_second_dispatch(monkeypatch):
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

    async def append_event(
        session, signal_id, route, account_ref, phase, state, native_key=None
    ):
        assert signal_id == SIGNAL.signal_id
        key = (route, account_ref, phase)
        if key in events:
            return False
        events.add(key)
        if phase == "result":
            assert (state, native_key) == ("accepted", "17")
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
    monkeypatch.setattr(
        cli,
        "route_plan",
        lambda signal, route, now: (
            "eligible_for_native_checks"
            if route == "kiwoom_mock_kr"
            else "unsupported_product"
        ),
    )
    monkeypatch.setattr(cli, "append_event", append_event)
    monkeypatch.setattr(cli, "native_place", place)
    monkeypatch.setattr(cli, "project_signal", project)
    args = Namespace(confirm=True, quantity=2, price=Decimal("12000"))
    sessions = Sessions()
    asyncio.run(cli.fan_out(sessions, SIGNAL, args))
    asyncio.run(cli.fan_out(sessions, SIGNAL, args))
    assert calls == ["kiwoom_mock_kr"]
