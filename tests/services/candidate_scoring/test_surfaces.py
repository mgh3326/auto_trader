from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.core.db import get_db
from app.middleware.auth import AuthMiddleware
from app.routers import candidate_scoring
from app.services.candidate_scoring import forward
from app.services.candidate_scoring.policy import load_policy
from app.services.candidate_scoring.price_factors import Bar, price_factors
from app.services.candidate_scoring.ranking import Candidate, Observation
from app.services.candidate_scoring.runs import build_payload

CUTOFF = datetime(2026, 11, 30, tzinfo=UTC)


def bar(close: int, event_at: datetime, observed_at: datetime) -> Bar:
    return Bar(Decimal(close), Decimal(close), None, event_at, observed_at, "fixture")


def test_price_windows_exclude_versions_written_at_cutoff():
    bars = [
        bar(index, CUTOFF - timedelta(days=21 - index), CUTOFF - timedelta(hours=1))
        for index in range(1, 21)
    ]
    bars.append(bar(200, CUTOFF - timedelta(minutes=30), CUTOFF))
    factors = price_factors(bars, CUTOFF)
    assert set(factors) == {"distance_to_support", "momentum", "rsi", "volatility"}
    assert factors["rsi"].value == Decimal(100)
    assert factors["distance_to_support"].value == Decimal(19)
    assert factors["rsi"].event_at == CUTOFF - timedelta(days=1)
    assert factors["rsi"].first_observed_at == CUTOFF - timedelta(hours=1)


@pytest.mark.asyncio
async def test_evaluation_requires_exact_horizon_bar(monkeypatch):
    next_day = CUTOFF + timedelta(days=1)
    later_day = CUTOFF + timedelta(days=2)
    monkeypatch.setattr(
        forward,
        "daily_bars",
        AsyncMock(
            return_value={
                "A": [bar(100, CUTOFF, CUTOFF), bar(110, next_day, later_day)],
                "B": [bar(100, CUTOFF, CUTOFF), bar(90, later_day, later_day)],
            }
        ),
    )
    known = CUTOFF - timedelta(hours=1)
    candidates = [
        Candidate("A", {"momentum": Observation(Decimal(2), known, known, "fixture")}),
        Candidate("B", {"momentum": Observation(Decimal(1), known, known, "fixture")}),
    ]
    payload = build_payload(
        {"buy": candidates, "sell": candidates}, CUTOFF, "upbit", load_policy()
    )
    report = await forward.evaluate_run(
        SimpleNamespace(),
        "upbit",
        {**payload, "run_id": "fixture", "cutoff_at": CUTOFF.isoformat()},
        CUTOFF + timedelta(days=8),
    )
    first = report["horizons"]["1"]
    assert first["buy"]["net_forward_returns"] == {"A": "197/2000"}
    assert first["sell"]["net_forward_returns"] == {"A": "-203/2000"}
    assert first["buy"]["missing_symbols"] == ["B"]
    assert first["buy"]["metrics"]["momentum"]["sample_size"] == 1
    assert first["buy"]["metrics"]["momentum"]["rank_ic"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enabled", "configured", "supplied", "status"),
    [
        (False, "fixture", "fixture", 404),
        (True, "", "fixture", 403),
        (True, "fixture", "wrong", 401),
        (True, "fixture", None, 401),
        (True, "fixture", "fixture", 200),
    ],
)
async def test_read_api_token_gates_before_session(
    monkeypatch, enabled, configured, supplied, status
):
    monkeypatch.setattr(settings, "candidate_scoring_enabled", enabled)
    monkeypatch.setattr(settings, "candidate_scoring_read_token", configured)
    read = AsyncMock(return_value={"buy": [{"symbol": "A", "rank": 1}], "sell": []})
    monkeypatch.setattr(candidate_scoring, "read_run", read)
    app = FastAPI()
    app.include_router(candidate_scoring.router)
    app.add_middleware(AuthMiddleware)
    calls = []

    async def fixture_session():
        calls.append("entered")
        yield object()

    app.dependency_overrides[get_db] = fixture_session
    headers = {"X-Candidate-Scoring-Read-Token": supplied} if supplied else {}
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            candidate_scoring.PATH, params={"market": "kr", "limit": 1}, headers=headers
        )
    assert response.status_code == status
    if status == 200:
        assert response.json() == {"buy": [{"symbol": "A", "rank": 1}], "sell": []}
        assert calls == ["entered"]
    else:
        assert not calls
        read.assert_not_awaited()


@pytest.mark.asyncio
async def test_sell_membership_keeps_proven_symbols_from_partial_holdings():
    from app.services.candidate_scoring.inputs import symbols_at

    def mapped(rows):
        return SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: rows))

    observed = CUTOFF - timedelta(hours=1)
    db = SimpleNamespace(
        execute=AsyncMock(
            side_effect=[
                mapped([{"symbol": "WATCH", "allowed_side": "buy"}]),
                mapped(
                    [
                        {
                            "account": "kis:test-account",
                            "observed_at": observed,
                            "reasons": ["holdings_completeness_unknown"],
                            "holdings": [
                                {"symbol": "HELD", "currency": "USD", "quantity": "5"},
                                {"symbol": "ZERO", "currency": "USD", "quantity": "0"},
                                {"symbol": "KR", "currency": "KRW", "quantity": "1"},
                            ],
                        }
                    ]
                ),
                SimpleNamespace(scalars=lambda: ["MOVER"]),
            ]
        ),
    )
    sides, coverage = await symbols_at(db, "us", CUTOFF)
    assert sides == {"buy": {"WATCH", "MOVER"}, "sell": {"WATCH", "HELD"}}
    assert coverage == {
        "holdings": "snapshot_partial",
        "holdings_oldest_observed_at": observed.isoformat(),
    }


@pytest.mark.asyncio
async def test_binance_news_uses_crypto_scope_with_exact_symbol(monkeypatch):
    from app.services.candidate_scoring import non_price

    known = CUTOFF - timedelta(hours=1)
    fetch = AsyncMock(
        return_value=[
            {
                "symbol": "BTCUSDT",
                "direction": "negative",
                "published_at": known,
                "observed_at": known,
                "feed_source": "fixture",
            }
        ]
    )
    monkeypatch.setattr(non_price, "_fetch", fetch)
    values = {"BTCUSDT": {}}
    await non_price.add_non_price(SimpleNamespace(), "binance", CUTOFF, values)
    assert fetch.await_args.args[2]["market"] == "crypto"
    assert fetch.await_args.args[2]["symbols"] == ["BTCUSDT"]
    assert values["BTCUSDT"]["news_direction"].value == Decimal(-1)
