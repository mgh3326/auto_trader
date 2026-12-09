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
    conn.info = {}
    app = FastAPI()
    app.add_middleware(RequestTraceMiddleware)
    dispatch = engine.sync_engine.dispatch

    @app.get("/test")
    async def handler():
        dispatch.begin(conn)
        dispatch.before_cursor_execute(
            conn, None, "SET TRANSACTION READ ONLY", (), Mock(), False
        )
        assert not conn.execute.called
        for _ in range(2):
            dispatch.before_cursor_execute(conn, None, "SELECT 1", (), Mock(), False)

    client = TestClient(app)
    statements = []
    for request_id in ("board-123", "board-456"):
        conn.reset_mock()
        assert (
            client.get("/test", headers={"X-Request-ID": request_id}).headers[
                "X-Request-ID"
            ]
            == request_id
        )
        conn.execute.assert_called_once()
        statement, parameters = conn.execute.call_args.args
        statements.append(str(statement))
        tag = "at-" + hashlib.sha256(request_id.encode()).hexdigest()[:32]
        assert parameters == {"request_tag": tag}
        assert tag not in str(statement)
    assert statements[0] == statements[1]

    conn.reset_mock()
    dispatch.begin(conn)
    dispatch.before_cursor_execute(conn, None, "SELECT 1", (), Mock(), False)
    conn.execute.assert_not_called()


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


def test_main_trace_reports_mapped_domain_error_status(caplog):
    from app.main import create_app
    from app.services.domain_errors import SymbolNotFoundError

    app = create_app()

    @app.get("/health/trace-domain-error")
    async def handler():
        raise SymbolNotFoundError("missing")

    with caplog.at_level("INFO", logger="app.monitoring.request_trace"):
        response = TestClient(app, raise_server_exceptions=False).get(
            "/health/trace-domain-error", headers={"X-Request-ID": "board-123"}
        )

    assert response.status_code == 404
    assert response.headers["X-Request-ID"] == "board-123"
    assert len(caplog.records) >= 1
    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name == "app.monitoring.request_trace"
    ]
    assert len(messages) == 1
    assert "route=/health/trace-domain-error status=404 " in messages[0]
