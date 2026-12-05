"""hk 8471: order request routes — gates before DB, read-only GET, closed codes."""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.config import Settings, settings
from app.core.db import get_db
from app.middleware.auth import AuthMiddleware
from app.routers import order_requests
from tests.services.order_proposals.order_request_support import (
    EMAIL,
    KR_BUY_ID,
    KR_MOCK_ID,
    PROPOSAL_ID,
    US_MOCK_ID,
    FakeDb,
    FakeStore,
    MockSendSpy,
    Spy,
    make_deps,
    quote_bar,
)

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

BASE = "/trading/api/order-requests"
HEADERS = {"X-Order-Approval-Token": "board-secret", "X-Operator-Email": EMAIL}
BODY = {"plan_id": KR_BUY_ID, "account": "kis_live", "request_id": "req-00000001"}


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(settings, "ORDER_REQUESTS_ENABLED", True)
    monkeypatch.setattr(settings, "ORDER_APPROVAL_BOARD_TOKEN", "board-secret")
    monkeypatch.setattr(settings, "ORDER_APPROVAL_OPERATOR_EMAILS", EMAIL)


class _World:
    def __init__(self) -> None:
        self.db = FakeDb(quote=quote_bar())
        self.store = FakeStore()
        self.create_proposal = Spy(PROPOSAL_ID)
        self.publish = Spy(("pending_operator_approval", {}))
        self.mock_send = MockSendSpy()
        self.opened: list[str] = []

    def app(self) -> FastAPI:
        app = FastAPI()
        app.include_router(order_requests.router)
        app.add_middleware(AuthMiddleware)

        async def session():
            self.opened.append("db")
            yield self.db

        def deps():
            self.opened.append("deps")
            return make_deps(
                self.db,
                store=self.store,
                create_proposal=self.create_proposal,
                publish=self.publish,
                mock_send=self.mock_send,
            )

        app.dependency_overrides[get_db] = session
        app.dependency_overrides[order_requests.get_deps] = deps
        return app

    async def call(self, method: str, path: str, **kwargs):
        async with AsyncClient(
            transport=ASGITransport(app=self.app()), base_url="https://test"
        ) as client:
            return await client.request(method, BASE + path, **kwargs)


@pytest.mark.parametrize(
    ("method", "path"),
    [("GET", f"/preview?plan_id={KR_BUY_ID}"), ("POST", "")],
)
@pytest.mark.parametrize(
    ("setting", "headers", "status"),
    [
        (("ORDER_REQUESTS_ENABLED", False), HEADERS, 404),
        (("ORDER_APPROVAL_BOARD_TOKEN", ""), HEADERS, 403),
        (("ORDER_APPROVAL_OPERATOR_EMAILS", " , "), HEADERS, 403),
        (("STRATEGY_APPROVAL_TOKEN", "board-secret"), HEADERS, 403),
        (None, {"X-Operator-Email": EMAIL}, 401),
        (None, {**HEADERS, "X-Order-Approval-Token": "wrong"}, 401),
        (None, {"X-Order-Approval-Token": "board-secret"}, 403),
        (None, {**HEADERS, "X-Operator-Email": "intruder@example.com"}, 403),
        (
            None,
            [
                ("X-Order-Approval-Token", "board-secret"),
                ("X-Operator-Email", EMAIL),
                ("X-Operator-Email", EMAIL),
            ],
            403,
        ),
    ],
)
async def test_order_request_gates_refuse_before_db(
    configured, monkeypatch, method, path, setting, headers, status
):
    if setting is not None:
        monkeypatch.setattr(settings, *setting)
    world = _World()

    response = await world.call(method, path, headers=headers, json=BODY)

    assert response.status_code == status
    assert world.opened == []
    assert world.db.statements == [] and world.store.writes == []


async def test_order_requests_need_no_approval_board_switch(configured, monkeypatch):
    monkeypatch.setattr(settings, "ORDER_APPROVAL_BOARD_ENABLED", False)
    response = await _World().call(
        "GET", f"/preview?plan_id={KR_BUY_ID}", headers=HEADERS
    )
    assert response.status_code == 200


async def test_session_cookie_does_not_substitute(configured):
    world = _World()
    response = await world.call(
        "POST",
        "",
        headers={"X-Operator-Email": EMAIL},
        cookies={"session": "any"},
        json=BODY,
    )
    assert response.status_code == 401 and world.opened == []


@pytest.mark.parametrize("value", ["TRUE", "1", "yes", "on", " true"])
def test_order_requests_gate_opens_only_on_exact_true(value):
    assert Settings._exact_true_ingest_gate(value) is False
    field = Settings.model_fields["ORDER_REQUESTS_ENABLED"]
    assert field.default is False
    validators = Settings.__pydantic_decorators__.field_validators
    covered = validators["_exact_true_ingest_gate"].info.fields
    assert "ORDER_REQUESTS_ENABLED" in covered


async def test_get_preview_is_read_only(configured):
    world = _World()

    response = await world.call(
        "GET", f"/preview?plan_id={KR_BUY_ID}&account=kis_live", headers=HEADERS
    )

    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    body = response.json()
    assert body["order"]["limit_price"] == "70000"
    assert body["order"]["estimated_cost"]["basis"] == "estimated"
    assert body["quote"]["first_received_at"]
    assert world.db.statements[0] == "SET TRANSACTION READ ONLY"
    assert all(s.startswith("SELECT") for s in world.db.statements[1:])
    assert world.db.commits == 0
    assert world.store.writes == [] and world.store.locked == []
    assert world.create_proposal.calls == [] and world.publish.calls == []
    assert world.mock_send.entered == []


def test_the_only_order_request_get_route_is_the_preview():
    gets = {
        route.path for route in order_requests.router.routes if "GET" in route.methods
    }
    assert gets == {BASE + "/preview"}


async def test_get_on_the_create_path_is_not_allowed(configured):
    world = _World()
    response = await world.call("GET", "", headers=HEADERS)
    assert response.status_code == 405 and world.store.writes == []


async def test_preview_of_a_missing_plan_is_404(configured):
    response = await _World().call("GET", "/preview?plan_id=999", headers=HEADERS)
    assert response.status_code == 404
    assert response.json()["detail"] == {"error": "plan_not_found"}


async def test_post_live_creates_a_pending_board_proposal(configured):
    world = _World()

    response = await world.call("POST", "", headers=HEADERS, json=BODY)

    assert response.status_code == 200
    body = response.json()
    assert body["outcome"] == "pending_operator_approval"
    assert body["approval_channel"] == "board"
    assert body["proposal_id"] == str(PROPOSAL_ID)
    ((_, kwargs),) = world.create_proposal.calls
    assert kwargs["approval_channel"] == "board"
    assert world.store.requests["req-00000001"].requested_by == f"board:{EMAIL}"
    assert world.mock_send.entered == []


async def test_post_mock_sends_through_the_mock_path(configured):
    world = _World()
    response = await world.call(
        "POST",
        "",
        headers=HEADERS,
        json={
            "plan_id": US_MOCK_ID,
            "account": "alpaca_paper",
            "request_id": "req-00000002",
        },
    )
    assert response.status_code == 200
    assert response.json()["outcome"] == "accepted"
    assert world.mock_send.sends == 1 and world.create_proposal.calls == []


async def test_post_refusal_is_a_closed_code(configured):
    world = _World()
    response = await world.call(
        "POST",
        "",
        headers=HEADERS,
        json={**BODY, "plan_id": KR_MOCK_ID},
    )
    assert response.status_code == 409
    assert response.json()["detail"] == {
        "error": "plan_mock_only",
        "remedies": ["watchlist_add_enables_live_next_plan"],
    }
    assert world.store.writes == [] and world.create_proposal.calls == []


@pytest.mark.parametrize(
    "body",
    [
        {**BODY, "quantity": 100},
        {**BODY, "limit_price": "1"},
        {**BODY, "request_id": "short"},
        {**BODY, "request_id": "has space 000"},
        {**BODY, "plan_id": "101"},
        {**BODY, "plan_id": 0},
    ],
)
async def test_post_body_is_closed(configured, body):
    world = _World()
    response = await world.call("POST", "", headers=HEADERS, json=body)
    assert response.status_code == 422
    assert world.store.writes == [] and world.create_proposal.calls == []


def test_order_request_routes_are_registered_on_the_app():
    from app.main import create_app

    paths = {
        (route.path, method)
        for route in create_app().routes
        for method in getattr(route, "methods", ()) or ()
    }
    assert (BASE + "/preview", "GET") in paths
    assert (BASE, "POST") in paths
