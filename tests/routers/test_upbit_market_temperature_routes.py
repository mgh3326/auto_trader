from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.core.db import get_db
from app.middleware.auth import AuthMiddleware
from app.routers import crypto_market_temperature, upbit_market_snapshot

TEMPERATURE_PATH = "/trading/api/crypto-market-temperature"
SNAPSHOT_PATH = "/trading/api/market-snapshot/upbit"
SCORING_HEADERS = {"X-Candidate-Scoring-Read-Token": "coin-token"}
RESEARCH_HEADERS = {"X-Research-Minutes-Ingest-Token": "snapshot-token"}


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr(settings, "candidate_scoring_enabled", True)
    monkeypatch.setattr(settings, "candidate_scoring_read_token", "coin-token")
    monkeypatch.setattr(settings, "RESEARCH_MINUTES_INGEST_ENABLED", True)
    monkeypatch.setattr(settings, "RESEARCH_MINUTES_INGEST_TOKEN", "snapshot-token")
    application = FastAPI()
    application.add_middleware(AuthMiddleware)
    application.include_router(crypto_market_temperature.router)
    application.include_router(upbit_market_snapshot.router)
    db = Mock()
    db.commit = AsyncMock()

    async def session():
        yield db

    application.dependency_overrides[get_db] = session
    return application, db


@pytest.mark.asyncio
async def test_temperature_read_uses_candidate_scoring_gate(app, monkeypatch):
    application, db = app
    read = AsyncMock(return_value=[{"session_date": date(2026, 12, 10)}])
    monkeypatch.setattr(crypto_market_temperature, "read_snapshots", read)
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="http://test"
    ) as client:
        denied = await client.get(f"{TEMPERATURE_PATH}?from=2026-12-10&to=2026-12-10")
        allowed = await client.get(
            f"{TEMPERATURE_PATH}?from=2026-12-10&to=2026-12-10", headers=SCORING_HEADERS
        )
    assert denied.status_code == 403
    assert allowed.status_code == 200
    assert allowed.json()["sessions"] == [{"session_date": "2026-12-10"}]
    read.assert_awaited_once()


@pytest.mark.asyncio
async def test_temperature_post_on_demand_writes_one_snapshot(app, monkeypatch):
    application, db = app
    day = datetime.now(UTC).date() - timedelta(days=1)
    snapshot = {"session_date": day, "composite": 11}
    build = AsyncMock(return_value=snapshot)
    insert = AsyncMock(return_value=True)
    monkeypatch.setattr(crypto_market_temperature, "build_snapshot", build)
    monkeypatch.setattr(crypto_market_temperature, "insert_snapshot", insert)
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="http://test"
    ) as client:
        response = await client.post(
            TEMPERATURE_PATH, json={"run": True}, headers=SCORING_HEADERS
        )
    assert response.status_code == 200
    assert response.json()["status"] == "committed"
    build.assert_awaited_once()
    insert.assert_awaited_once_with(db, snapshot)
    db.commit.assert_awaited_once()


@pytest.mark.asyncio
async def test_duplicate_temperature_post_returns_persisted_winner(app, monkeypatch):
    application, db = app
    day = datetime.now(UTC).date() - timedelta(days=1)
    recomputed = {"session_date": day, "composite": 7, "computed_at": "new"}
    stored = {"session_date": day, "composite": 11, "computed_at": "old"}
    monkeypatch.setattr(
        crypto_market_temperature, "build_snapshot", AsyncMock(return_value=recomputed)
    )
    monkeypatch.setattr(
        crypto_market_temperature, "insert_snapshot", AsyncMock(return_value=False)
    )
    read = AsyncMock(return_value=stored)
    monkeypatch.setattr(crypto_market_temperature, "read_snapshot", read)
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="http://test"
    ) as client:
        response = await client.post(
            TEMPERATURE_PATH, json={"run": True}, headers=SCORING_HEADERS
        )
    assert response.status_code == 200
    assert response.json() == {
        "status": "already_recorded",
        "snapshot": {**stored, "session_date": day.isoformat()},
    }
    read.assert_awaited_once_with(db, day)


@pytest.mark.asyncio
async def test_snapshot_read_uses_research_minutes_gate(app, monkeypatch):
    application, _ = app
    get_snapshot = AsyncMock(return_value={"rankings": {"gainers": []}})
    monkeypatch.setattr(upbit_market_snapshot, "get_snapshot", get_snapshot)
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="http://test"
    ) as client:
        denied = await client.get(SNAPSHOT_PATH)
        allowed = await client.get(SNAPSHOT_PATH, headers=RESEARCH_HEADERS)
    assert denied.status_code == 401
    assert allowed.status_code == 200
    get_snapshot.assert_awaited_once()
