"""P7 machine/board authentication occurs before any database lookup."""

import httpx
import pytest
from fastapi import FastAPI, Request

from app.core.config import settings
from app.middleware import auth

pytestmark = pytest.mark.asyncio
PATH = "/trading/api/binance-spot-pilot/status"


def application():
    app = FastAPI()
    app.add_middleware(auth.AuthMiddleware)

    @app.get(PATH)
    async def status(request: Request):
        return {"origin": request.scope["state"]["binance_spot_pilot_origin"]}

    return app


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setenv("BINANCE_SPOT_LIVE_PILOT_ENABLED", "true")
    monkeypatch.setattr(settings, "ORDER_APPROVAL_BOARD_TOKEN", "board-token")
    monkeypatch.setattr(
        settings, "ORDER_APPROVAL_OPERATOR_EMAILS", "operator@example.com"
    )
    monkeypatch.setattr(settings, "BINANCE_SPOT_PILOT_FILLWIRE_TOKEN", "fillwire-token")
    monkeypatch.setattr(
        settings, "PUBLIC_API_PATHS", ["/trading/api/binance-spot-pilot"]
    )

    def forbidden_db():
        raise AssertionError("authentication opened a database session")

    monkeypatch.setattr(auth, "AsyncSessionLocal", forbidden_db)


async def call(headers):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=application()), base_url="http://test"
    ) as c:
        return await c.get(PATH, headers=headers)


async def test_board_origin_requires_board_token_and_operator(configured):
    response = await call(
        {
            "X-Order-Approval-Token": "board-token",
            "X-Operator-Email": "operator@example.com",
        }
    )
    assert response.status_code == 200 and response.json()["origin"] == "board"
    assert (await call({"X-Order-Approval-Token": "board-token"})).status_code == 403
    assert (
        await call(
            {
                "X-Order-Approval-Token": "board-token",
                "X-Operator-Email": "other@example.com",
            }
        )
    ).status_code == 403


async def test_fillwire_origin_requires_its_own_token(configured):
    response = await call({"X-Binance-Spot-Pilot-Fillwire-Token": "fillwire-token"})
    assert response.status_code == 200 and response.json()["origin"] == "fillwire"
    assert (
        await call({"X-Binance-Spot-Pilot-Fillwire-Token": "board-token"})
    ).status_code == 401
    assert (await call({"Cookie": "session=anything"})).status_code == 401


async def test_duplicate_or_mixed_credentials_are_refused(configured):
    assert (
        await call(
            [
                ("X-Binance-Spot-Pilot-Fillwire-Token", "fillwire-token"),
                ("X-Binance-Spot-Pilot-Fillwire-Token", "fillwire-token"),
            ]
        )
    ).status_code == 401
    assert (
        await call(
            {
                "X-Binance-Spot-Pilot-Fillwire-Token": "fillwire-token",
                "X-Order-Approval-Token": "board-token",
            }
        )
    ).status_code == 401


async def test_token_collision_refuses_both_origins(configured, monkeypatch):
    monkeypatch.setattr(settings, "BINANCE_SPOT_PILOT_FILLWIRE_TOKEN", "board-token")
    assert (
        await call({"X-Binance-Spot-Pilot-Fillwire-Token": "board-token"})
    ).status_code == 403
    assert (
        await call(
            {
                "X-Order-Approval-Token": "board-token",
                "X-Operator-Email": "operator@example.com",
            }
        )
    ).status_code == 403


@pytest.mark.parametrize("value", ["false", "TRUE", "1", ""])
async def test_gate_is_exact_and_precedes_auth_and_database(
    configured, monkeypatch, value
):
    monkeypatch.setenv("BINANCE_SPOT_LIVE_PILOT_ENABLED", value)
    assert (
        await call({"X-Binance-Spot-Pilot-Fillwire-Token": "fillwire-token"})
    ).status_code == 404
