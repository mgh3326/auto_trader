import hashlib
from unittest.mock import Mock
from uuid import UUID

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.db import build_engine
from app.monitoring.request_trace import RequestTraceMiddleware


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
