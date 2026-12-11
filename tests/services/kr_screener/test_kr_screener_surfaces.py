import importlib.util
import io
import json
from datetime import date
from pathlib import Path

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.core.db import get_db
from app.middleware.auth import AuthMiddleware
from app.routers import kr_on_demand
from app.routers.kr_screener import router
from scripts.kr_screener import read_quantus_top10, read_toss_full_set

_PREFIX = "/trading/api/kr-screener"
_RUNS = "/runs?preset=low_per_high_roe&date=2026-12-07"
_GRADES = "/grades?date=2026-12-07"
_TOKEN = {"X-Candidate-Scoring-Read-Token": "synthetic-token"}


@pytest.fixture
def screener_http(monkeypatch):
    monkeypatch.setattr(settings, "candidate_scoring_enabled", True)
    monkeypatch.setattr(settings, "candidate_scoring_read_token", "synthetic-token")
    app = FastAPI()
    app.add_middleware(AuthMiddleware)
    app.include_router(router)
    app.include_router(kr_on_demand.router)
    queries = []

    class OrderedResult(list):
        def mappings(self):
            return self

        def one(self):
            return self[0]

        def one_or_none(self):
            return self[0] if self else None

    class Database:
        async def execute(self, statement, params):
            queries.append((str(statement), params))
            if "AS fnguide_latest_observed_date" in str(statement):
                rows = [
                    {
                        "fnguide_latest_observed_date": {"Finance": "2026-12-05"},
                        "krx_official_completion": {"kospi": "2026-12-07T09:00:00Z"},
                    }
                ]
            elif "FROM public.kr_grade_runs" in str(statement):
                rows = [{"id": "example-run", "definition_version": 1, "row_count": 1}]
            elif "FROM public.kr_grade_rows" in str(statement):
                rows = [{"symbol": "000001", "points": {"value_grade": "75"}}]
            else:
                rows = [
                    {
                        "preset_id": "low_per_high_roe",
                        "rows": [{"symbol": "000001", "rank": 1}],
                    }
                ]
            return OrderedResult(rows)

    async def session():
        yield Database()

    app.dependency_overrides[get_db] = session
    return app, queries


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/presets", _RUNS, _GRADES])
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
        assert len(response.json()["presets"]) == 29
        toss = next(p for p in response.json()["presets"] if p["id"] == "toss_10")
        assert toss["family"] == "toss_v1" and toss["version"] == 1
        assert not queries
        response = await client.get(_PREFIX + _RUNS, headers=_TOKEN)
        assert response.status_code == 200
        assert response.json()["runs"][0]["rows"][0]["symbol"] == "000001"
        assert queries[0][1] == {"preset": "low_per_high_roe", "day": date(2026, 12, 7)}
        assert (await client.post(_PREFIX + _RUNS, headers=_TOKEN)).status_code == 422
        response = await client.get(_PREFIX + _GRADES, headers=_TOKEN)
        assert response.status_code == 200
        assert response.json()["run"]["rows"] == [
            {"symbol": "000001", "points": {"value_grade": "75"}}
        ]
        assert response.json()["input_freshness"] == {
            "fnguide_latest_observed_date": {"Finance": "2026-12-05", "Invest": None},
            "krx_official_completion": {
                "kospi": "2026-12-07T09:00:00Z",
                "kosdaq": None,
            },
        }
        assert queries[-2][1] == {"run_id": "example-run"}
        assert len(queries) == 5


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
    assert migration.down_revision == "20261209_hk8611_market_temp"
    for table in ("kr_screener_runs", "kr_screener_rows"):
        assert f"BEFORE UPDATE OR DELETE ON research.{table}" in ddl
        assert f"BEFORE TRUNCATE ON research.{table}" in ddl
    assert "NEW.publication_xid := pg_current_xact_id()" in ddl
    assert "OR NEW.rank > run_passed" in ddl
    assert "BEFORE INSERT ON research.kr_screener_rows" in ddl
    assert "IS DISTINCT FROM pg_current_xact_id()" in ddl
    assert (
        "AFTER INSERT ON research.kr_screener_runs DEFERRABLE INITIALLY DEFERRED" in ddl
    )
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


def test_comparison_uses_first_ten_even_with_a_larger_page(tmp_path):
    path = tmp_path / "top20.json"
    path.write_text(
        json.dumps(
            {
                "country": "KR",
                "page": 1,
                "page_size": 20,
                "stocks": [{"ticker": f"A{i:06d}"} for i in range(1, 21)],
            }
        )
    )
    assert read_quantus_top10(path, "low_per_high_roe", date(2026, 12, 7))[1] == tuple(
        f"{i:06d}" for i in range(1, 11)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "refreshed,reason",
    [
        (True, "universe_coverage_unavailable"),
        (False, "official_market_cap_unavailable"),
    ],
)
async def test_cutoff_coverage_refuses_publication_and_overlap(
    monkeypatch, refreshed, reason
):
    from datetime import UTC, datetime

    from app.core import db
    from scripts import kr_screener

    day = date(2026, 12, 7)
    cutoff = datetime(2026, 12, 8, tzinfo=UTC)
    writes = []

    class Result:
        def __init__(self, rows=()):
            self.rows = rows

        def mappings(self):
            return self.rows

        def scalar_one(self):
            return refreshed

    class Database:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            pass

        async def execute(self, statement, params=None):
            if "SELECT u.symbol" in str(statement):
                # A surviving row; the refreshed member is missing from the legacy query.
                return Result(
                    [
                        {
                            "symbol": "000002",
                            "exchange": "KOSPI",
                            "sector": None,
                            "known_at": cutoff,
                        }
                    ]
                )
            return Result()

        async def commit(self):
            writes.append("commit")

    async def persist(*args, **kwargs):
        writes.append("insert")

    monkeypatch.setattr(db, "AsyncSessionLocal", Database)
    monkeypatch.setattr(kr_screener, "persist", persist)
    _, run = kr_screener._parse(
        ["run", "--preset", "low_per_high_roe", "--date", day.isoformat(), "--commit"]
    )
    refused = await kr_screener._run(run, day, cutoff, None)
    assert refused["mode"] == "refused"
    assert refused["runs"][0]["unavailable_reason"] == reason
    assert not writes

    _, compare = kr_screener._parse(
        ["compare", "--preset", "low_per_high_roe", "--quantus", "unused.json"]
    )
    result = await kr_screener._run(compare, day, cutoff, ("000002",))
    evidence = result["runs"][0]["comparison"]
    assert evidence["overlap_at_10"] is None
    assert evidence["missed"][0]["reason"] == reason


def test_grade_ddl_bounds_each_child_even_after_deferred_check():
    from runpy import run_path

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    sql = io.StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": sql}
    )
    revision = (
        Path(__file__).resolve().parents[3]
        / "alembic/versions/20261209_hk8615_kr_grades.py"
    )
    with Operations.context(context):
        run_path(str(revision))["upgrade"]()
    ddl = sql.getvalue()
    assert "ordinal integer NOT NULL CHECK (ordinal > 0)" in ddl
    assert "UNIQUE (run_id, ordinal)" in ddl
    assert "IF NEW.ordinal > declared_count THEN" in ddl
    assert "BEFORE INSERT ON research.kr_grade_rows" in ddl
    assert "AFTER INSERT ON research.kr_grade_runs DEFERRABLE INITIALLY DEFERRED" in ddl


def test_toss_capture_requires_complete_unique_kr_rows(tmp_path):
    path = tmp_path / "toss.json"
    rows = [["A0013Y0"], ["A000010"]]
    data = {"pid": "2", "nat": "kr", "total": 2, "rows": rows}
    path.write_text(json.dumps({"2": data}))
    assert read_toss_full_set(path, "toss_2") == ("0013Y0", "000010")
    rows[1] = rows[0]
    path.write_text(json.dumps({"2": data}))
    with pytest.raises(ValueError, match="duplicate"):
        read_toss_full_set(path, "toss_2")
    path.write_text(json.dumps({"2": {**data, "rows": rows[:1]}}))
    with pytest.raises(ValueError, match="complete result set"):
        read_toss_full_set(path, "toss_2")


def _on_demand_migration_sql(direction):
    from runpy import run_path

    path = Path(__file__).resolve().parents[3]
    path /= "alembic/versions/20261211_hk8727_kr_on_demand.py"
    migration = run_path(str(path))

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    sql = io.StringIO()
    context = MigrationContext.configure(
        dialect_name="postgresql", opts={"as_sql": True, "output_buffer": sql}
    )
    with Operations.context(context):
        migration[direction]()
    return migration, sql.getvalue()


def test_on_demand_migration_moves_tables_and_retargets_publication_triggers():
    migration, upgrade = _on_demand_migration_sql("upgrade")
    _, downgrade = _on_demand_migration_sql("downgrade")
    for table in migration["_TABLES"]:
        assert f"ALTER TABLE research.{table} SET SCHEMA public" in upgrade
        assert f"ALTER TABLE public.{table} SET SCHEMA research" in downgrade
        assert f"CREATE VIEW research.{table} WITH (security_invoker = true)" in upgrade
        assert f"DROP VIEW research.{table}" in downgrade
    for function, table in migration["_REFERENCES"].items():
        assert f"research.{function}()'::regprocedure" in upgrade
        assert f"'research.{table}', 'public.{table}'" in upgrade
        assert f"'public.{table}', 'research.{table}'" in downgrade
    assert "TO at_factortrail_reader" in upgrade
    assert "GRANT UPDATE (result) ON public.kr_on_demand_runs TO at_app" in upgrade
    assert "GRANT SELECT, INSERT ON research.kr_screener_runs" in upgrade


def test_on_demand_migration_checks_nonempty_receipts_under_lock():
    _, downgrade = _on_demand_migration_sql("downgrade")
    assert "DROP TABLE public.kr_on_demand_runs" in downgrade
    lock = "LOCK TABLE public.kr_on_demand_runs IN ACCESS EXCLUSIVE MODE"
    guard = "IF EXISTS (SELECT FROM public.kr_on_demand_runs)"
    assert (
        downgrade.index(lock) < downgrade.index(guard) < downgrade.index("DROP TABLE")
    )


def test_receipt_fnguide_freshness_requires_publication_before_cutoff():
    from app.services.kr_screener.inputs import _INPUT_FRESHNESS

    query = str(_INPUT_FRESHNESS)
    assert "WHEN CAST(:cutoff AS timestamptz) IS NULL THEN true" in query
    assert "THEN pg_xact_commit_timestamp(xmin) < :cutoff" in query
