"""P7 HTTP gates refuse before the journal and preserve authenticated origin."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal

import httpx
import pytest
from fastapi import FastAPI

from app.core.config import settings
from app.middleware.auth import AuthMiddleware
from app.routers import binance_spot_pilot as api
from app.services.brokers.binance.spot_live_pilot.client import ClientError

pytestmark = pytest.mark.asyncio
PREFIX = "/trading/api/binance-spot-pilot"
BOARD = {
    "X-Order-Approval-Token": "board-token",
    "X-Operator-Email": "operator@example.com",
}
MACHINE = {"X-Binance-Spot-Pilot-Fillwire-Token": "fillwire-token"}
BODY = {
    "request_id": "ticket-1",
    "symbol": "BTCUSDT",
    "side": "BUY",
    "limit_price": "100",
    "qty": "1",
    "rationale": "a valid rationale",
}


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv("BINANCE_SPOT_LIVE_PILOT_ENABLED", "true")
    monkeypatch.setattr(settings, "ORDER_APPROVAL_BOARD_TOKEN", "board-token")
    monkeypatch.setattr(
        settings, "ORDER_APPROVAL_OPERATOR_EMAILS", "operator@example.com"
    )
    monkeypatch.setattr(settings, "BINANCE_SPOT_PILOT_FILLWIRE_TOKEN", "fillwire-token")


def application():
    app = FastAPI()
    app.add_middleware(AuthMiddleware)
    app.include_router(api.router)
    return app


async def request(method, path, *, headers=None, body=None):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application()), base_url="http://test"
    ) as c:
        return await c.request(method, PREFIX + path, headers=headers, json=body)


async def test_confirmation_and_incomplete_line_refuse_before_runtime(
    configured, monkeypatch
):
    def forbidden():
        raise AssertionError("opened journal")

    monkeypatch.setattr(api, "_runtime", forbidden)
    bad = await request("POST", "/orders", headers=BOARD, body=BODY)
    assert (
        bad.status_code == 409 and bad.json()["detail"]["reason"] == "order_gate_closed"
    )
    fillwire = await request(
        "POST",
        "/orders",
        headers={**MACHINE, "X-Binance-Spot-Pilot-Confirm": "ticket-1"},
        body={**BODY, "side": "SELL", "rationale": None, "line_ref": "line-1"},
    )
    assert (
        fillwire.status_code == 409
        and fillwire.json()["detail"]["reason"] == "line_authority_required"
    )


async def test_authenticated_origin_and_fillwire_line_reach_admission(
    configured, monkeypatch
):
    captured = []

    @asynccontextmanager
    async def runtime():
        yield object(), object()

    class FakeAdmission:
        def __init__(self, journal, client):
            pass

        async def place(self, claim, confirmation):
            captured.append((claim, confirmation))
            return {"client_order_id": claim.key, "status": "accepted"}

    monkeypatch.setattr(api, "_runtime", runtime)
    monkeypatch.setattr(api, "Admission", FakeAdmission)
    board = await request(
        "POST",
        "/orders",
        headers={**BOARD, "X-Binance-Spot-Pilot-Confirm": "ticket-1"},
        body=BODY,
    )
    fillwire = await request(
        "POST",
        "/orders",
        headers={**MACHINE, "X-Binance-Spot-Pilot-Confirm": "ticket-1"},
        body={
            **BODY,
            "side": "SELL",
            "line_ref": "line-1",
            "line_price": "100",
            "rationale": "exit line",
        },
    )
    assert board.status_code == fillwire.status_code == 200
    assert captured[0][0].origin == "board" and captured[0][0].time_in_force == "GTC"
    claim = captured[1][0]
    assert (claim.origin, claim.side, claim.time_in_force) == (
        "fillwire",
        "SELL",
        "IOC",
    )
    assert (claim.line_ref, claim.line_price, claim.rationale) == (
        "line-1",
        Decimal("100"),
        "exit line",
    )


async def test_disabled_bnb_refuses_both_sides_before_runtime(configured, monkeypatch):
    def forbidden():
        raise AssertionError("opened journal")

    monkeypatch.setattr(api, "_runtime", forbidden)
    for side in ("BUY", "SELL"):
        result = await request(
            "POST",
            "/orders",
            headers={**BOARD, "X-Binance-Spot-Pilot-Confirm": "ticket-1"},
            body={**BODY, "symbol": "BNBUSDT", "side": side},
        )
        assert result.status_code == 409
        assert result.json()["detail"]["reason"] == "bnb_fee_bound_unproven"


async def test_board_rationale_and_body_origin_cannot_be_forged(configured):
    headers = {**BOARD, "X-Binance-Spot-Pilot-Confirm": "ticket-1"}
    short = await request(
        "POST", "/orders", headers=headers, body={**BODY, "rationale": "short"}
    )
    assert (
        short.status_code == 409
        and short.json()["detail"]["reason"] == "rationale_required"
    )
    forged = await request(
        "POST", "/orders", headers=headers, body={**BODY, "origin": "fillwire"}
    )
    assert forged.status_code == 422
    floating = await request(
        "POST", "/orders", headers=headers, body={**BODY, "qty": 1.0}
    )
    assert floating.status_code == 422


async def test_status_reports_readiness_failure_without_a_journal(
    configured, monkeypatch
):
    @asynccontextmanager
    async def unavailable(*, lease=True):
        raise ClientError("margin_permission_unproven")
        yield

    monkeypatch.setattr(api, "_runtime", unavailable)
    response = await request("GET", "/status", headers=MACHINE)
    assert response.status_code == 200
    assert (
        response.json()["ready"] is False
        and response.json()["reason"] == "margin_permission_unproven"
    )
    assert response.json()["orders_today"] is None


async def test_cancel_requires_matching_confirmation_before_runtime(
    configured, monkeypatch
):
    def forbidden():
        raise AssertionError("opened journal")

    monkeypatch.setattr(api, "_runtime", forbidden)
    response = await request(
        "POST",
        "/orders/p7-owned/cancel",
        headers={**BOARD, "X-Binance-Spot-Pilot-Confirm": "other"},
        body={"request_id": "cancel-1"},
    )
    assert (
        response.status_code == 409
        and response.json()["detail"]["reason"] == "order_gate_closed"
    )


async def test_order_view_contains_only_the_pilot_claim_and_fill_fields():
    events = [
        {
            "id": 1,
            "kind": "claim",
            "event_key": "p7-owned",
            "request_id": "ticket-1",
            "symbol": "BTCUSDT",
            "side": "BUY",
            "origin": "board",
            "time_in_force": "GTC",
            "limit_price": Decimal("100"),
            "quantity": Decimal("1"),
            "rationale": "a valid rationale",
            "line_ref": None,
            "recorded_at": datetime.now(UTC),
            "details": {},
        },
        {
            "id": 2,
            "kind": "fill",
            "event_key": "p7-owned",
            "details": {"trade_id": "1", "commission": "0.01"},
        },
    ]
    result = api._orders(events)
    assert result[0]["rationale"] == "a valid rationale"
    assert (
        result[0]["origin"] == "board" and result[0]["fills"][0]["commission"] == "0.01"
    )


async def test_main_application_registers_the_disabled_pilot(monkeypatch):
    monkeypatch.setenv("BINANCE_SPOT_LIVE_PILOT_ENABLED", "false")
    from app.main import app

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        response = await c.get(PREFIX + "/status")
    assert response.status_code == 404
