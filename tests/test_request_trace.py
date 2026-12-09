import hashlib
from unittest.mock import Mock
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import build_engine
from app.monitoring.request_trace import RequestTraceMiddleware
from app.services.retro_v1.envelope import read_snapshot


def test_request_id_passthrough_and_db_tagging():
    engine = build_engine("postgresql+asyncpg://nobody:x@127.0.0.1:1/test_db")
    conn = Mock()
    app = FastAPI()
    app.add_middleware(RequestTraceMiddleware)

    @app.get("/test")
    async def handler():
        engine.sync_engine.dispatch.begin(conn)

    response = TestClient(app).get("/test", headers={"X-Request-ID": "board-123"})
    assert response.headers["X-Request-ID"] == "board-123"
    tag = hashlib.sha256(b"board-123").hexdigest()[:32]
    conn.exec_driver_sql.assert_called_once_with(
        f"SET LOCAL application_name = 'at-{tag}'"
    )

    conn.reset_mock()
    engine.sync_engine.dispatch.begin(conn)
    conn.exec_driver_sql.assert_not_called()


def test_request_id_generated_for_missing_or_invalid_header():
    app = FastAPI()
    app.add_middleware(RequestTraceMiddleware)
    client = TestClient(app)

    missing = client.get("/missing").headers["X-Request-ID"]
    invalid = client.get("/missing", headers={"X-Request-ID": "'unsafe'"}).headers[
        "X-Request-ID"
    ]
    assert UUID(hex=missing).version == UUID(hex=invalid).version == 4
    assert missing != invalid


@pytest.mark.integration
@pytest.mark.asyncio
async def test_postgres_tag_is_local_to_the_request_transaction(
    db_session, monkeypatch
):
    monkeypatch.setenv("DB_POOL_CLASS", "queue")
    monkeypatch.setenv("DB_POOL_SIZE", "1")
    engine = build_engine(db_session.bind.url.render_as_string(hide_password=False))
    app = FastAPI()
    app.add_middleware(RequestTraceMiddleware)
    query = text("SELECT pg_backend_pid(), current_setting('application_name')")

    @app.get("/test")
    async def handler():
        async with AsyncSession(engine) as session, read_snapshot(session):
            pid, tag = (await session.execute(query)).one()
            return {"pid": pid, "tag": tag}

    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get("/test", headers={"X-Request-ID": "board-123"})
        tag = "at-" + hashlib.sha256(b"board-123").hexdigest()[:32]
        assert response.json()["tag"] == tag

        async with engine.connect() as conn:
            pid, application_name = (await conn.execute(query)).one()
        assert pid == response.json()["pid"]
        assert application_name != tag
    finally:
        await engine.dispose()
