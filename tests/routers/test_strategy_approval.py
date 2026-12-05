"""hk 8221: strategy list and approve/pause gates, without a database."""

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy.exc import DBAPIError

from app.core.config import Settings, settings
from app.core.db import get_db
from app.middleware.auth import AuthMiddleware
from app.routers.strategy_registry import STRATEGIES_PATH, router

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

EMAIL = "operator@example.com"
BODY = {"request_id": "req-1", "code_sha": "a" * 40, "market": "upbit"}
HEADERS = {"X-Strategy-Approval-Token": "secret", "X-Operator-Email": EMAIL}
APPROVED = {"approval_id": "id-1", "version": 3, "stage": "live", "replayed": False}


class FakeDb:
    def __init__(self, result=None, error=None, rows=()):
        self.result, self.error, self.rows = result, error, rows
        self.params, self.ended = [], []

    async def execute(self, query, params):
        self.params.append(params)
        if self.error:
            raise self.error
        return self

    def scalar_one(self):
        return self.result

    def mappings(self):
        return self.rows

    async def commit(self):
        self.ended.append("commit")

    async def rollback(self):
        self.ended.append("rollback")


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(settings, "STRATEGY_APPROVAL_ENABLED", True)
    monkeypatch.setattr(settings, "STRATEGY_APPROVAL_TOKEN", "secret")
    monkeypatch.setattr(
        settings, "STRATEGY_APPROVAL_OPERATOR_EMAILS", f"other@example.com, {EMAIL}"
    )
    monkeypatch.setattr(settings, "STRATEGY_REGISTRY_READ_ENABLED", True)
    monkeypatch.setattr(settings, "STRATEGY_REGISTRY_READ_TOKEN", "read")


async def call(db, method="POST", path="/s1/approve", **kwargs):
    app = FastAPI()
    app.include_router(router)
    app.add_middleware(AuthMiddleware)
    opened = []

    async def session():
        opened.append(True)
        yield db

    app.dependency_overrides[get_db] = session
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as client:
        response = await client.request(method, STRATEGIES_PATH + path, **kwargs)
    return response, opened


@pytest.mark.parametrize("action", ["approve", "pause"])
@pytest.mark.parametrize(
    ("setting", "headers", "status"),
    [
        (("STRATEGY_APPROVAL_ENABLED", False), HEADERS, 403),
        (("STRATEGY_APPROVAL_TOKEN", ""), HEADERS, 403),
        (("STRATEGY_APPROVAL_OPERATOR_EMAILS", " , "), HEADERS, 403),
        (("STRATEGY_REGISTRY_READ_TOKEN", "secret"), HEADERS, 403),
        (
            ("STRATEGY_APPROVAL_OPERATOR_EMAILS", "ops"),
            {**HEADERS, "X-Operator-Email": "ops"},
            403,
        ),
        (None, {"X-Operator-Email": EMAIL}, 401),
        (None, {**HEADERS, "X-Strategy-Approval-Token": "wrong"}, 401),
        (None, {"X-Strategy-Registry-Token": "read", "X-Operator-Email": EMAIL}, 401),
        (None, {"X-Strategy-Approval-Token": "secret"}, 403),
        (None, {**HEADERS, "X-Operator-Email": "Operator@example.com"}, 403),
        (None, {**HEADERS, "X-Operator-Email": "unknown@example.com"}, 403),
        (None, [*HEADERS.items(), ("X-Operator-Email", "x@example.com")], 403),
    ],
)
async def test_gate_refusals_open_no_database_session(
    configured, monkeypatch, action, setting, headers, status
):
    if setting:
        monkeypatch.setattr(settings, *setting)
    db = FakeDb(APPROVED)
    response, opened = await call(db, path=f"/s1/{action}", json=BODY, headers=headers)
    assert response.status_code == status
    assert opened == db.params == db.ended == []


@pytest.mark.parametrize("value", ["TRUE", "1", "yes", " true", "", "false"])
async def test_only_exact_true_opens_the_gate(value):
    assert Settings._exact_true_ingest_gate(value) is False
    assert Settings._exact_true_ingest_gate("true") is True


async def test_approve_passes_the_verified_operator_and_commits(configured):
    db = FakeDb(APPROVED)
    response, _ = await call(db, json=BODY, headers=HEADERS)
    assert response.status_code == 200
    assert response.json() == {"strategy_id": "s1", "action": "approve", **APPROVED}
    assert db.params == [
        {**BODY, "strategy_id": "s1", "action": "approve", "operator_email": EMAIL}
    ]
    assert db.ended == ["commit"]


@pytest.mark.parametrize(
    ("refused", "status"),
    [
        ("strategy_not_found", 404),
        ("not_live_candidate", 409),
        ("not_live", 409),
        ("code_sha_mismatch", 409),
        ("market_mismatch", 409),
        ("request_id_conflict", 409),
    ],
)
async def test_function_refusals_never_commit(configured, refused, status):
    db = FakeDb({"refused": refused})
    response, _ = await call(db, json=BODY, headers=HEADERS)
    assert (response.status_code, response.json()) == (status, {"detail": refused})
    assert db.ended == ["rollback"]


async def test_unprovisioned_role_is_503(configured):
    class Denied(Exception):
        sqlstate = "42501"

    db = FakeDb(error=DBAPIError("SELECT", {}, Denied()))
    response, _ = await call(db, json=BODY, headers=HEADERS)
    assert response.status_code == 503
    assert db.ended == ["rollback"]


@pytest.mark.parametrize(
    "change",
    [{"request_id": ""}, {"code_sha": "abc"}, {"market": "mars"}, {"extra": 1}],
)
async def test_invalid_body_reaches_no_database_write(configured, change):
    db = FakeDb(APPROVED)
    response, _ = await call(db, json={**BODY, **change}, headers=HEADERS)
    assert response.status_code == 422
    assert db.params == []


@pytest.mark.parametrize(
    ("enabled", "token", "status"),
    [(False, "read", 404), (True, "wrong", 401), (True, "secret", 401)],
)
async def test_list_uses_the_read_gate(configured, monkeypatch, enabled, token, status):
    monkeypatch.setattr(settings, "STRATEGY_REGISTRY_READ_ENABLED", enabled)
    response, opened = await call(
        FakeDb(), "GET", "", headers={"X-Strategy-Registry-Token": token}
    )
    assert response.status_code == status
    assert opened == []


async def test_list_returns_history_and_budget(configured):
    row = {
        "strategy_id": "s1",
        "stage": "paused",
        "history": [{"evidence_refs": ["strategy-approval:id-1"], "metrics": {}}],
    }
    db = FakeDb(rows=[row], result="2100000")
    response, _ = await call(
        db,
        "GET",
        "?market=upbit",
        headers={"X-Strategy-Registry-Token": "read"},
    )
    assert response.json() == {
        "market": "upbit",
        "strategies": [
            {
                **row,
                "budget": {
                    "market_budget_krw": "2100000",
                    "default_symbol_budget_krw": "1500000",
                },
            }
        ],
    }
    assert db.params == [{"market": "upbit"}, {"market": "upbit"}]


async def test_activity_read_uses_registry_gate_and_returns_projection(
    configured, monkeypatch
):
    from app.routers import strategy_registry

    row = {
        "strategy_id": "s1",
        "stage": "mock_running",
        "markets": ["us"],
        "history": [{"stage": "mock_running"}],
    }

    async def project(db, **kwargs):
        return {"strategy_id": "s1", "stage": kwargs["stage"], "status": "mock_running"}

    monkeypatch.setattr(strategy_registry, "strategy_activity", project)
    db = FakeDb(rows=[row])
    denied, opened = await call(
        db,
        "GET",
        "/s1/activity",
        headers={"X-Strategy-Registry-Token": "wrong"},
    )
    assert denied.status_code == 401
    assert opened == db.params == []

    response, _ = await call(
        db,
        "GET",
        "/s1/activity",
        headers={"X-Strategy-Registry-Token": "read"},
    )
    assert response.status_code == 200
    assert response.json() == {
        "strategy_id": "s1",
        "stage": "mock_running",
        "status": "mock_running",
    }
