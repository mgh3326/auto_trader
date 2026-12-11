from datetime import UTC, date, datetime
from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.config import settings
from app.core.db import get_db
from app.middleware.auth import AuthMiddleware
from app.routers import benchmarks
from app.services.benchmarks.store import BenchmarkRun

_RUNS = "/trading/api/benchmarks/quantus_signals/runs"
_COMPARE = (
    "/trading/api/benchmarks/compare?provider=quantus_signals&preset=rs&date=2026-12-11"
)
_BODY = {"run": True, "preset": "rs", "date": "2026-12-11"}
_TOKEN = {"X-Benchmark-Capture-Token": "fixture-write"}


def test_capture_requires_own_gate_token_and_explicit_run(monkeypatch):
    app = FastAPI()
    app.include_router(benchmarks.router)
    app.add_middleware(AuthMiddleware)
    fake_db = object()
    app.dependency_overrides[get_db] = lambda: fake_db
    result = BenchmarkRun(
        uuid4(),
        "quantus_signals",
        "rs",
        date(2026, 12, 11),
        datetime.now(UTC),
        {},
        {},
        "failed",
        failure_reason="rate_limited",
    )
    capture = AsyncMock(return_value=result)
    monkeypatch.setattr(benchmarks, "capture", capture)
    monkeypatch.setattr(settings, "candidate_scoring_enabled", True)
    monkeypatch.setattr(settings, "candidate_scoring_read_token", "fixture-read")
    monkeypatch.setattr(settings, "benchmark_capture_enabled", False)
    monkeypatch.setattr(settings, "benchmark_capture_token", "fixture-write")
    with TestClient(app) as client:
        assert client.post(_RUNS, headers=_TOKEN, json=_BODY).status_code == 404
        monkeypatch.setattr(settings, "benchmark_capture_enabled", True)
        assert (
            client.post(
                _RUNS,
                headers={"X-Candidate-Scoring-Read-Token": "fixture-read"},
                json=_BODY,
            ).status_code
            == 403
        )
        assert (
            client.post(_RUNS, headers=_TOKEN, json={**_BODY, "run": False}).status_code
            == 422
        )
        assert client.get(_COMPARE, headers=_TOKEN).status_code == 403
        capture.assert_not_awaited()
        response = client.post(_RUNS, headers=_TOKEN, json=_BODY)
        assert response.status_code == 200
        assert response.json() == {
            "run_id": str(result.run_id),
            "status": "failed",
            "failure_reason": "rate_limited",
            "session": None,
        }
        assert capture.await_args.args[:4] == (
            fake_db,
            "quantus_signals",
            "rs",
            result.day,
        )


def test_compare_uses_latest_same_session_screener_run(monkeypatch):
    from app.services.benchmarks.store import BenchmarkRow

    app = FastAPI()
    app.include_router(benchmarks.router)
    app.add_middleware(AuthMiddleware)
    db = AsyncMock()
    app.dependency_overrides[get_db] = lambda: db
    day = date(2026, 12, 11)
    result = BenchmarkRun(
        uuid4(),
        "quantus_screener",
        "low_per_high_roe",
        day,
        datetime.now(UTC),
        {},
        {},
        "partial",
        rows=(BenchmarkRow("KOSPI", "005930", "A005930", 10, {}),),
        total=30,
        truncated=True,
        session=day,
    )
    latest = AsyncMock(return_value=result)
    own_run = uuid4()
    read_runs = AsyncMock(
        return_value=[
            {
                "id": own_run,
                "status": "computed",
                "missing_metrics": [],
                "rows": [{"symbol": "005930", "rank": 1}],
            },
            {"id": uuid4(), "rows": []},
        ]
    )
    monkeypatch.setattr(benchmarks, "latest", latest)
    monkeypatch.setattr(benchmarks, "read_runs", read_runs)
    monkeypatch.setattr(settings, "candidate_scoring_enabled", True)
    monkeypatch.setattr(settings, "candidate_scoring_read_token", "fixture-read")
    with TestClient(app) as client:
        response = client.get(
            "/trading/api/benchmarks/compare",
            params={
                "provider": result.provider,
                "preset": result.preset,
                "date": day.isoformat(),
            },
            headers={"X-Candidate-Scoring-Read-Token": "fixture-read"},
        )
    assert response.status_code == 200
    assert response.json()["ours_run_id"] == str(own_run)
    assert response.json()["overlap_at_10"] == response.json()["overlap_all"] == 1
    assert response.json()["status"] == "observed_only"
    latest.assert_awaited_once_with(db, result.provider, result.preset, day)
    read_runs.assert_awaited_once_with(db, result.preset, day)


def test_compare_rejects_mismatched_and_unassigned_sessions(monkeypatch):
    from dataclasses import replace

    app = FastAPI()
    app.include_router(benchmarks.router)
    app.add_middleware(AuthMiddleware)
    app.dependency_overrides[get_db] = lambda: AsyncMock()
    day = date(2026, 12, 11)
    run = BenchmarkRun(
        uuid4(),
        "quantus_screener",
        "low_per_high_roe",
        day,
        datetime.now(UTC),
        {},
        {},
        "session_mismatch",
        failure_reason="session_mismatch",
        session=date(2026, 12, 10),
    )
    fetch = AsyncMock(side_effect=[run, replace(run, status="partial", session=None)])
    read_runs = AsyncMock()
    monkeypatch.setattr(benchmarks, "latest", fetch)
    monkeypatch.setattr(benchmarks, "read_runs", read_runs)
    monkeypatch.setattr(settings, "candidate_scoring_enabled", True)
    monkeypatch.setattr(settings, "candidate_scoring_read_token", "fixture-read")
    with TestClient(app) as client:
        for expected in ("session_mismatch", "benchmark_session_unavailable"):
            response = client.get(
                "/trading/api/benchmarks/compare",
                params={
                    "provider": run.provider,
                    "preset": run.preset,
                    "date": day.isoformat(),
                },
                headers={"X-Candidate-Scoring-Read-Token": "fixture-read"},
            )
            assert response.status_code == 409
            assert response.json() == {"detail": expected}
    read_runs.assert_not_awaited()


def test_signal_compare_only_subtracts_determinate_board_observations(monkeypatch):
    from app.services.benchmarks.store import BenchmarkRow

    app = FastAPI()
    app.include_router(benchmarks.router)
    db = AsyncMock()
    db.execute.return_value.scalar_one = lambda: {}
    app.dependency_overrides[get_db] = lambda: db
    day = date(2026, 12, 11)
    result = BenchmarkRun(
        uuid4(),
        "quantus_signals",
        "rs",
        day,
        datetime.now(UTC),
        {},
        {},
        "partial",
        rows=tuple(
            BenchmarkRow("KOSPI", symbol, "A" + symbol, None, {"rs": {"value": value}})
            for symbol, value in [("000001", "89"), ("000002", None), ("000004", "90")]
        ),
        session=day,
    )
    monkeypatch.setattr(benchmarks, "latest", AsyncMock(return_value=result))
    monkeypatch.setattr(
        benchmarks,
        "read_signals",
        AsyncMock(
            return_value={
                "run": {"run_id": 1},
                "signals": [
                    {"symbol": f"{i:06}", "exchange": "KOSPI"} for i in range(1, 5)
                ],
            }
        ),
    )
    with TestClient(app) as client:
        response = client.get(_COMPARE)
    assert response.status_code == 200
    assert response.json()["ours_only"] == ["000001"]
    assert response.json()["overlap_all"] == 1
