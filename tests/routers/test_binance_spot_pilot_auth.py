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


@pytest.mark.parametrize("origin", ["board", "fillwire"])
async def test_authenticated_exception_event_has_no_raw_pilot_credential(
    configured, monkeypatch, origin
):
    from sentry_sdk.consts import DEFAULT_OPTIONS
    from sentry_sdk.utils import event_from_exception

    from app.monitoring.sentry import _before_send

    secret = "opaque-p7-test-secret-37kQ"
    headers = {"X-Binance-Spot-Pilot-Fillwire-Token": secret}
    if origin == "board":
        monkeypatch.setattr(settings, "ORDER_APPROVAL_BOARD_TOKEN", secret)
        headers = {
            "X-Order-Approval-Token": secret,
            "X-Operator-Email": "operator@example.com",
        }
    else:
        monkeypatch.setattr(settings, "BINANCE_SPOT_PILOT_FILLWIRE_TOKEN", secret)

    app = FastAPI()
    app.add_middleware(auth.AuthMiddleware)

    @app.get(PATH)
    async def failing(request: Request):
        assert all(
            key.lower()
            not in {b"x-order-approval-token", b"x-binance-spot-pilot-fillwire-token"}
            for key, _value in request.scope["headers"]
        )
        raise RuntimeError("synthetic downstream failure")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        with pytest.raises(
            RuntimeError, match="synthetic downstream failure"
        ) as caught:
            await client.get(PATH, headers=headers)
    traceback = caught.value.__traceback__
    while (
        traceback
        and traceback.tb_frame.f_globals.get("__name__") != "httpx._transports.asgi"
    ):
        traceback = traceback.tb_next
    assert traceback is not None and traceback.tb_next is not None
    event, hint = event_from_exception(
        (type(caught.value), caught.value, traceback.tb_next),
        client_options={**DEFAULT_OPTIONS, "include_local_variables": True},
    )
    sanitized = _before_send(event, hint)
    assert sanitized is not None and secret not in repr(sanitized)


@pytest.mark.parametrize("origin", ["board", "fillwire"])
async def test_authentication_exception_fails_closed_without_exposing_token(
    configured, monkeypatch, origin
):
    secret = "opaque-auth-error-token"
    if origin == "board":
        monkeypatch.setattr(settings, "ORDER_APPROVAL_BOARD_TOKEN", secret)
        headers = {
            "X-Order-Approval-Token": secret,
            "X-Operator-Email": "operator@example.com",
        }
    else:
        monkeypatch.setattr(settings, "BINANCE_SPOT_PILOT_FILLWIRE_TOKEN", secret)
        headers = {"X-Binance-Spot-Pilot-Fillwire-Token": secret}

    def fail_comparison(*_args):
        raise RuntimeError(secret)

    monkeypatch.setattr(auth.hmac, "compare_digest", fail_comparison)
    response = await call(headers)
    assert response.status_code == 403 and secret not in response.text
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
