"""hk 8543 — order draft read routes: gates before DB, READ ONLY, grouping."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.config import Settings, settings
from app.core.db import get_db
from app.middleware.auth import AuthMiddleware
from app.routers import order_drafts
from app.services.order_drafts import store
from app.services.order_drafts.vocabulary import OrderDraftRefused

pytestmark = pytest.mark.unit

BASE = "/trading/api/order-drafts"
EMAIL = "robin@example.com"
HEADERS = {"X-Order-Approval-Token": "board-secret", "X-Operator-Email": EMAIL}


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(settings, "ORDER_DRAFTS_ENABLED", True)
    monkeypatch.setattr(settings, "ORDER_APPROVAL_BOARD_TOKEN", "board-secret")
    monkeypatch.setattr(settings, "ORDER_APPROVAL_OPERATOR_EMAILS", EMAIL)


class FakeDb:
    def __init__(self) -> None:
        self.statements: list[str] = []
        self.commits = 0

    async def execute(self, statement: Any) -> None:
        self.statements.append(str(statement))

    async def commit(self) -> None:
        self.commits += 1


class _World:
    def __init__(self) -> None:
        self.db = FakeDb()
        self.opened: list[str] = []
        self.list_calls: list[dict[str, Any]] = []
        self.get_calls: list[str] = []

    def app(self) -> FastAPI:
        app = FastAPI()
        app.include_router(order_drafts.router)
        app.add_middleware(AuthMiddleware)

        async def session():
            self.opened.append("db")
            yield self.db

        app.dependency_overrides[get_db] = session
        return app

    async def call(self, method: str, path: str, **kwargs):
        async with AsyncClient(
            transport=ASGITransport(app=self.app()), base_url="https://test"
        ) as client:
            return await client.request(method, BASE + path, **kwargs)


def _draft(**overrides) -> store.StoredVersion:
    base = {
        "draft_key": "draft-0001",
        "version": 1,
        "kind": "buy",
        "account_mode": "kis_live",
        "market": "kr",
        "symbol": "005930",
        "session": "krx_regular",
        "side": "buy",
        "trigger": None,
        "limit_price": "70000",
        "quantity": "10",
        "max_notional": None,
        "currency": "KRW",
        "target_price": None,
        "stop_price": None,
        "reduce_basis": None,
        "quote_price": None,
        "quote_observed_at": None,
        "valid_until": "2026-12-14T09:00:00+00:00",
        "group_key": "samsung-1",
        "source": "dots",
        "source_ref": None,
        "note": None,
        "created_by": "dots",
        "created_at": "2026-12-07T09:00:00+00:00",
        "open": True,
        "events": (),
    }
    return store.StoredVersion(**{**base, **overrides})


@pytest.mark.parametrize(
    ("setting", "headers", "status"),
    [
        (("ORDER_DRAFTS_ENABLED", False), HEADERS, 404),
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
@pytest.mark.parametrize("path", ["", "/draft-0001"])
@pytest.mark.asyncio
async def test_draft_gates_refuse_before_db(
    configured, monkeypatch, path, setting, headers, status
):
    if setting is not None:
        monkeypatch.setattr(settings, *setting)
    world = _World()

    response = await world.call("GET", path, headers=headers)

    assert response.status_code == status
    assert world.opened == []
    assert world.db.statements == []


@pytest.mark.asyncio
async def test_session_cookie_does_not_substitute(configured):
    world = _World()
    response = await world.call(
        "GET", "", headers={"X-Operator-Email": EMAIL}, cookies={"session": "any"}
    )
    assert response.status_code == 401 and world.opened == []


@pytest.mark.parametrize("value", ["TRUE", "1", "yes", "on", " true"])
def test_drafts_gate_opens_only_on_exact_true(value):
    assert Settings._exact_true_ingest_gate(value) is False
    field = Settings.model_fields["ORDER_DRAFTS_ENABLED"]
    assert field.default is False
    validators = Settings.__pydantic_decorators__.field_validators
    covered = validators["_exact_true_ingest_gate"].info.fields
    assert "ORDER_DRAFTS_ENABLED" in covered


@pytest.mark.asyncio
async def test_list_is_read_only_and_groups_by_group_key(configured, monkeypatch):
    world = _World()

    async def list_drafts(db, **kwargs):
        world.list_calls.append(kwargs)
        return [
            store.DraftGroup(
                group_key="samsung-1",
                drafts=(_draft(), _draft(draft_key="draft-0002", kind="add_on")),
            )
        ]

    monkeypatch.setattr(order_drafts.service, "list_drafts", list_drafts)

    response = await world.call(
        "GET",
        "?open=true&market=kr&account_mode=kis_live&group_key=samsung-1",
        headers=HEADERS,
    )

    assert response.status_code == 200
    body = response.json()
    assert body["success"] is True
    assert [group["group_key"] for group in body["groups"]] == ["samsung-1"]
    assert [d["draft_key"] for d in body["groups"][0]["drafts"]] == [
        "draft-0001",
        "draft-0002",
    ]
    assert body["groups"][0]["drafts"][0]["limit_price"] == "70000"
    assert world.list_calls == [
        {
            "open_only": True,
            "market": "kr",
            "account_mode": "kis_live",
            "group_key": "samsung-1",
        }
    ]
    assert response.headers["Cache-Control"] == "no-store"
    assert world.db.statements[0] == (
        "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"
    )
    assert world.db.statements[1].startswith("SET LOCAL statement_timeout")
    assert world.db.commits == 0


@pytest.mark.asyncio
async def test_list_defaults_to_open_only(configured, monkeypatch):
    world = _World()

    async def list_drafts(db, **kwargs):
        world.list_calls.append(kwargs)
        return []

    monkeypatch.setattr(order_drafts.service, "list_drafts", list_drafts)

    response = await world.call("GET", "", headers=HEADERS)

    assert response.status_code == 200
    assert world.list_calls == [
        {"open_only": True, "market": None, "account_mode": None, "group_key": None}
    ]


@pytest.mark.asyncio
async def test_a_refused_filter_is_409(configured, monkeypatch):
    world = _World()

    async def list_drafts(db, **kwargs):
        raise OrderDraftRefused("invalid_market", field="market")

    monkeypatch.setattr(order_drafts.service, "list_drafts", list_drafts)

    response = await world.call("GET", "?market=jp", headers=HEADERS)

    assert response.status_code == 409
    assert response.json()["detail"] == {"error": "invalid_market", "field": "market"}


@pytest.mark.asyncio
async def test_get_returns_every_version(configured, monkeypatch):
    world = _World()

    async def get_draft(db, draft_key):
        world.get_calls.append(draft_key)
        return [_draft(), _draft(version=2)]

    monkeypatch.setattr(order_drafts.service, "get_draft", get_draft)

    response = await world.call("GET", "/draft-0001", headers=HEADERS)

    assert response.status_code == 200
    body = response.json()
    assert body["draft_key"] == "draft-0001"
    assert [version["version"] for version in body["versions"]] == [1, 2]
    assert world.get_calls == ["draft-0001"]


@pytest.mark.asyncio
async def test_get_of_a_missing_draft_is_404(configured, monkeypatch):
    world = _World()

    async def get_draft(db, draft_key):
        return None

    monkeypatch.setattr(order_drafts.service, "get_draft", get_draft)

    response = await world.call("GET", "/missing", headers=HEADERS)

    assert response.status_code == 404
    assert response.json()["detail"] == {"error": "draft_not_found"}


def test_draft_routes_are_registered_on_the_app():
    from app.main import create_app

    paths = {
        (route.path, method)
        for route in create_app().routes
        for method in getattr(route, "methods", ()) or ()
    }
    assert (BASE, "GET") in paths
    assert (BASE + "/{draft_key}", "GET") in paths
