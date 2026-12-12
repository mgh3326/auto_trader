from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pandas as pd
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.config import settings
from app.core.db import get_db
from app.middleware.auth import AuthMiddleware
from app.routers import benchmarks, kr_signals
from app.services.benchmarks.quantus import fetch_signals
from app.services.benchmarks.screeners import fetch_tradingview_coin
from app.services.benchmarks.store import BenchmarkRow, BenchmarkRun

DAY = date(2026, 12, 10)


@pytest.mark.asyncio
async def test_quantus_coin_board_and_breadth():
    headers = {"Last-Modified": "Fri, 11 Dec 2026 13:37:01 GMT"}

    def reply(request):
        if request.url.path.endswith("/meta.json"):
            return httpx.Response(
                200,
                headers=headers,
                json={
                    "schema": 6,
                    "signal_spec_version": 1,
                    "generated_at": "2026-12-11 22:37",
                    "close_dates": {"KR": "2026-12-11", "COIN": DAY.isoformat()},
                    "breadth": {"COIN": {"above200": 9.2, "adv": 15.9, "n": 466}},
                },
            )
        assert request.url.params["v"] == "202612112237"
        return httpx.Response(
            200,
            headers=headers,
            json=[
                {"country": "KR", "market": "KOSPI", "code": "A005930"},
                {"country": "COIN", "market": "Upbit", "code": "KRW-ESP", "rs": None},
                {"country": "COIN", "market": "Binance", "code": "ESPUSDT", "rs": 94},
            ],
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(reply)) as client:
        run = await fetch_signals(client, "rs", DAY, market="coin")
    assert run.status == "partial"
    assert run.session == DAY
    assert run.evidence["breadth"]["above200"] == {"value": "9.2", "unit": "%"}
    assert [(row.venue, row.symbol) for row in run.rows] == [
        ("Upbit", "KRW-ESP"),
        ("Binance", "ESPUSDT"),
    ]


@pytest.mark.asyncio
async def test_tradingview_coin_capture_uses_upbit_pair_identity(monkeypatch):
    from app.services.benchmarks import screeners

    query = AsyncMock(
        return_value=pd.DataFrame(
            {
                "symbol": ["UPBIT:BTCKRW", "UPBIT:USDTKRW"],
                "relative_volume": [2.1, 1.8],
            }
        )
    )
    monkeypatch.setattr(screeners.TvScreenerService, "query_crypto_screener", query)
    day = datetime.now(UTC).date() - timedelta(days=1)
    run = await fetch_tradingview_coin("vol", day)
    assert run.status == "partial"
    assert run.session == day
    assert run.evidence["exchange_basis"] == "Upbit KRW spot"
    assert [row.symbol for row in run.rows] == ["KRW-BTC"]
    assert run.rows[0].values["relative_volume_10d"]["value"] == "2.1"
    assert len(query.await_args.kwargs["where_clause"]) == 2


@pytest.mark.parametrize("provider", ["quantus_signals", "tradingview_screener"])
def test_coin_compare_and_confirmed_read_use_existing_gate(monkeypatch, provider):
    app = FastAPI()
    app.include_router(benchmarks.router)
    app.include_router(kr_signals.router)
    app.add_middleware(AuthMiddleware)
    db = AsyncMock()
    db.execute.return_value.scalar_one = lambda: {"insufficient_history": ["KRW-NEW"]}
    app.dependency_overrides[get_db] = lambda: db
    run = BenchmarkRun(
        uuid4(),
        provider,
        "high52",
        DAY,
        datetime.now(UTC),
        {"market": "coin"},
        {},
        "partial",
        rows=(
            BenchmarkRow("Upbit", "KRW-BTC", "KRW-BTC", None, {"stage": "near"}),
            BenchmarkRow("Upbit", "KRW-NEW", "KRW-NEW", None, {"stage": "near"}),
            BenchmarkRow("Binance", "NEWUSDT", "NEWUSDT", None, {"stage": "near"}),
        ),
        session=DAY,
    )
    monkeypatch.setattr(benchmarks, "latest", AsyncMock(return_value=run))
    ours = AsyncMock(
        return_value={
            "run": {"run_id": 15},
            "signals": [{"symbol": "KRW-BTC", "exchange": "Upbit"}],
        }
    )
    monkeypatch.setattr(benchmarks, "read_signals", ours)
    monkeypatch.setattr(kr_signals, "read_signals", ours)
    monkeypatch.setattr(settings, "candidate_scoring_enabled", True)
    monkeypatch.setattr(settings, "candidate_scoring_read_token", "fixture-read")
    headers = {"X-Candidate-Scoring-Read-Token": "fixture-read"}
    with TestClient(app) as client:
        read = f"/trading/api/kr-signals?date={DAY}&market=coin"
        assert client.get(read).status_code == 403
        assert (
            client.get(f"{read}&basis=provisional", headers=headers).status_code == 422
        )
        assert (
            client.get(read, headers=headers).json()["schema_version"]
            == "coin-signals/v1"
        )
        response = client.get(
            "/trading/api/benchmarks/compare",
            params={
                "date": DAY.isoformat(),
                "market": "coin",
                "provider": provider,
                "preset": "high52",
            },
            headers=headers,
        )
    assert response.status_code == 200
    assert response.json()["status"] == "observed_only"
    assert response.json()["overlap_all"] == 1
    assert response.json()["theirs_only"] == [
        {"symbol": "KRW-NEW", "reason": "insufficient_history"},
    ]
    assert ours.await_args.kwargs["market"] == "coin"


def test_toss_coin_records_unsupported_through_capture_gate(monkeypatch):
    app = FastAPI()
    app.include_router(benchmarks.router)
    app.add_middleware(AuthMiddleware)
    db = AsyncMock()
    app.dependency_overrides[get_db] = lambda: db

    async def capture_fixture(session, provider, preset, day, fetch, *, market):
        assert (session, provider, preset, day, market) == (
            db,
            "toss_screener",
            "rs",
            DAY,
            "coin",
        )
        return await fetch()

    monkeypatch.setattr(benchmarks, "capture", capture_fixture)
    monkeypatch.setattr(settings, "benchmark_capture_enabled", True)
    monkeypatch.setattr(settings, "benchmark_capture_token", "fixture-write")
    body = {"run": True, "date": DAY.isoformat(), "market": "coin", "preset": "rs"}
    with TestClient(app) as client:
        path = "/trading/api/benchmarks/toss_screener/runs"
        assert client.post(path, json=body).status_code == 403
        response = client.post(
            path, json=body, headers={"X-Benchmark-Capture-Token": "fixture-write"}
        )
    assert response.status_code == 200
    assert response.json()["status"] == "failed"
    assert response.json()["failure_reason"] == "unsupported"
