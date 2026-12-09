from datetime import date
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.core.db import get_db
from app.middleware.auth import AuthMiddleware
from app.routers import kr_market_temperature

PATH = "/trading/api/kr-market-temperature"
TOKEN = {"X-Candidate-Scoring-Read-Token": "synthetic-token"}


@pytest.fixture
def test_app(monkeypatch):
    monkeypatch.setattr(settings, "candidate_scoring_enabled", True)
    monkeypatch.setattr(settings, "candidate_scoring_read_token", "synthetic-token")
    app = FastAPI()
    app.add_middleware(AuthMiddleware)
    app.include_router(kr_market_temperature.router)
    db = Mock()
    db.execute = AsyncMock(return_value=Mock())
    db.execute.return_value.mappings.return_value = [
        {"session_date": date(2026, 12, 7)}
    ]
    opened = Mock()

    async def session():
        opened()
        yield db

    app.dependency_overrides[get_db] = session
    return app, db, opened


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "enabled,configured,headers,status",
    [
        (False, "synthetic-token", TOKEN, 404),
        (True, "", TOKEN, 403),
        (True, "synthetic-token", {}, 403),
        (True, "synthetic-token", {"X-Candidate-Scoring-Read-Token": "wrong"}, 401),
    ],
)
async def test_gate_runs_before_database(
    test_app, monkeypatch, enabled, configured, headers, status
):
    app, _, opened = test_app
    monkeypatch.setattr(settings, "candidate_scoring_enabled", enabled)
    monkeypatch.setattr(settings, "candidate_scoring_read_token", configured)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            f"{PATH}?from=2026-12-07&to=2026-12-08", headers=headers
        )
    assert response.status_code == status
    opened.assert_not_called()


@pytest.mark.asyncio
async def test_authorised_inclusive_read(test_app):
    app, db, _ = test_app
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            f"{PATH}?from=2026-12-07&to=2026-12-08", headers=TOKEN
        )
    assert response.status_code == 200
    assert response.json() == {
        "schema_version": "kr-market-temperature/v1",
        "sessions": [{"session_date": "2026-12-07"}],
    }
    query, binds = db.execute.call_args.args
    assert "BETWEEN :start AND :end" in str(query)
    assert binds == {"start": date(2026, 12, 7), "end": date(2026, 12, 8)}


@pytest.mark.asyncio
async def test_reversed_date_range_is_rejected(test_app):
    app, db, _ = test_app
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            f"{PATH}?from=2026-12-08&to=2026-12-07", headers=TOKEN
        )
    assert response.status_code == 422
    db.execute.assert_not_called()
