import importlib.util
import json
from datetime import date
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.core.db import get_db
from app.middleware.auth import AuthMiddleware
from app.routers.kr_screener import router
from scripts.kr_screener import read_quantus_top10

_PREFIX = "/trading/api/kr-screener"
_RUNS = "/runs?preset=low_per_high_roe&date=2026-12-07"
_TOKEN = {"X-Candidate-Scoring-Read-Token": "synthetic-token"}


@pytest.fixture
def screener_http(monkeypatch):
    monkeypatch.setattr(settings, "candidate_scoring_enabled", True)
    monkeypatch.setattr(settings, "candidate_scoring_read_token", "synthetic-token")
    app = FastAPI()
    app.add_middleware(AuthMiddleware)
    app.include_router(router)
    queries = []

    class Database:
        async def execute(self, statement, params):
            queries.append((str(statement), params))
            return self

        def mappings(self):
            return [
                {
                    "preset_id": "low_per_high_roe",
                    "rows": [{"symbol": "000001", "rank": 1}],
                }
            ]

    async def session():
        yield Database()

    app.dependency_overrides[get_db] = session
    return app, queries


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/presets", _RUNS])
@pytest.mark.parametrize(
    "enabled,configured,headers,status",
    [
        (False, "synthetic-token", _TOKEN, 404),
        (True, "", _TOKEN, 403),
        (True, "synthetic-token", {}, 403),
        (True, "synthetic-token", {"X-Candidate-Scoring-Read-Token": "wrong"}, 401),
    ],
)
async def test_gate_precedes_reads(
    screener_http, monkeypatch, path, enabled, configured, headers, status
):
    app, queries = screener_http
    assert not queries
    monkeypatch.setattr(settings, "candidate_scoring_enabled", enabled)
    monkeypatch.setattr(settings, "candidate_scoring_read_token", configured)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        assert (await client.get(_PREFIX + path, headers=headers)).status_code == status
    assert not queries


@pytest.mark.asyncio
async def test_authorized_reads(screener_http):
    app, queries = screener_http
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(_PREFIX + "/presets", headers=_TOKEN)
        assert response.status_code == 200
        assert len(response.json()["presets"]) == 18
        assert not queries
        response = await client.get(_PREFIX + _RUNS, headers=_TOKEN)
        assert response.status_code == 200
        assert response.json()["runs"][0]["rows"][0]["symbol"] == "000001"
        assert queries[0][1] == {"preset": "low_per_high_roe", "day": date(2026, 12, 7)}
        assert (await client.post(_PREFIX + _RUNS, headers=_TOKEN)).status_code == 404
        assert len(queries) == 1


def test_original_capture_schema_and_validation(tmp_path):
    path = tmp_path / "top10.json"
    day = date(2026, 12, 7)
    payload = {
        "country": "KR",
        "page": 1,
        "page_size": 10,
        "total": 20,
        "stocks": [{"ticker": "A000001", "country": "Korea"}, {"ticker": "A00000A"}],
    }
    path.write_text(json.dumps(payload))
    assert read_quantus_top10(path, "low_per_high_roe", day) == (
        day,
        ("000001", "00000A"),
    )
    with pytest.raises(ValueError, match="supply --date"):
        read_quantus_top10(path, "low_per_high_roe", None)
    payload["_preset"] = {"id": "deep_value"}
    path.write_text(json.dumps(payload))
    with pytest.raises(ValueError, match="another preset"):
        read_quantus_top10(path, "low_per_high_roe", day)


def test_migration_ddl_and_downgrade(monkeypatch):
    path = (
        Path(__file__).resolve().parents[3]
        / "alembic/versions/20261209_hk8614_kr_screener.py"
    )
    spec = importlib.util.spec_from_file_location("hk8614_migration", path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    statements = []
    monkeypatch.setattr(migration.op, "execute", statements.append)
    migration.upgrade()
    ddl = "\n".join(statements)
    assert migration.down_revision == "20261209_hk8577_draft_skipped"
    for table in ("kr_screener_runs", "kr_screener_rows"):
        assert f"BEFORE UPDATE OR DELETE ON research.{table}" in ddl
        assert f"BEFORE TRUNCATE ON research.{table}" in ddl
    assert "rolname = 'at_app'" in ddl
    assert "rolname = 'at_factortrail_reader'" in ddl
    assert (
        "GRANT SELECT, INSERT ON research.kr_screener_runs, research.kr_screener_rows TO at_app"
        in ddl
    )
    assert (
        "GRANT SELECT ON research.kr_screener_runs, research.kr_screener_rows TO at_factortrail_reader"
        in ddl
    )

    class Connection:
        def execute(self, statement):
            assert str(statement).startswith("SELECT EXISTS")
            return self

        def scalar_one(self):
            return True

    monkeypatch.setattr(migration.op, "get_bind", Connection)
    statements.clear()
    with pytest.raises(RuntimeError, match="contains records"):
        migration.downgrade()
    assert len(statements) == 1
    assert "ACCESS EXCLUSIVE" in statements[0]
