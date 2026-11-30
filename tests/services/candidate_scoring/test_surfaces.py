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
    third_day = CUTOFF + timedelta(days=3)
    monkeypatch.setattr(
        forward,
        "daily_bars",
        AsyncMock(
            return_value={
                "A": [
                    bar(500, CUTOFF, CUTOFF),
                    bar(100, next_day, next_day),
                    bar(110, later_day, later_day),
                ],
                "B": [bar(100, next_day, next_day), bar(90, third_day, third_day)],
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
@pytest.mark.parametrize("root_path", ["", "/test-prefix", "/portfolio"])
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
    monkeypatch, root_path, enabled, configured, supplied, status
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
        transport=ASGITransport(app=app, root_path=root_path), base_url="http://test"
    ) as client:
        response = await client.get(
            root_path + candidate_scoring.PATH,
            params={"market": "kr", "limit": 1},
            headers=headers,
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
        side_effect=[
            [
                {
                    "symbol": "BTCUSDT",
                    "direction": "negative",
                    "published_at": known,
                    "observed_at": known,
                    "feed_source": "fixture",
                }
            ],
            [{"symbol": "BTCUSDT", "pending_news": 2}],
        ]
    )
    monkeypatch.setattr(non_price, "_fetch", fetch)
    values = {"BTCUSDT": {}}
    pending = await non_price.add_non_price(
        SimpleNamespace(), "binance", CUTOFF, values
    )
    assert pending == {"BTCUSDT": 2}
    assert fetch.await_args.args[2]["market"] == "crypto"
    assert fetch.await_args.args[2]["symbols"] == ["BTCUSDT"]
    assert values["BTCUSDT"]["news_direction"].value == Decimal(-1)


def test_kr_horizon_uses_settlement_and_strict_cutoff():
    cutoff = datetime(2026, 11, 30, 8, tzinfo=UTC)
    first = datetime(2026, 11, 30, 11, tzinfo=UTC)
    second = first + timedelta(days=1)
    assert forward.closing_dates("kr", cutoff, 1) == [first, second]
    assert forward.closing_dates("kr", first, 0) == [second]


def test_revision_reconstructs_exactly_before_cutoff():
    from app.services.candidate_scoring.inputs import _bar_version

    first = CUTOFF - timedelta(hours=1)
    later = CUTOFF + timedelta(hours=1)
    row = {"close": Decimal(30), "ingested_at": later, "first_received_at": first}
    log = [
        {
            "observed_at": later,
            "prev_ingested_at": CUTOFF,
            "new_close": Decimal(30),
            "prev_close": Decimal(20),
        },
        {
            "observed_at": CUTOFF,
            "prev_ingested_at": first,
            "new_close": Decimal(20),
            "prev_close": Decimal(10),
        },
    ]
    assert _bar_version(row, log, ("close",), CUTOFF) == ({"close": Decimal(10)}, first)
    assert _bar_version(row, log[:1], ("close",), CUTOFF) is None
    assert _bar_version({**row, "close": Decimal(32)}, log, ("close",), CUTOFF) is None


def test_us_price_basis_requires_same_split_adjusted_collection():
    from dataclasses import replace

    entry = replace(bar(100, CUTOFF, CUTOFF), source="alpaca_iex")
    exit = replace(entry, event_at=CUTOFF + timedelta(days=1))
    assert forward._comparable("us", entry, exit)
    assert not forward._comparable("us", entry, replace(exit, source="yahoo_fallback"))
    assert not forward._comparable(
        "us", entry, replace(exit, first_observed_at=exit.event_at)
    )


def test_pending_news_affects_readiness_without_affecting_score():
    known = CUTOFF - timedelta(hours=1)
    candidates = [
        Candidate(
            "A",
            {"momentum": Observation(Decimal(1), known, known, "fixture")},
            pending_news=2,
        ),
        Candidate("B", {"momentum": Observation(Decimal(2), known, known, "fixture")}),
        Candidate("C", {}),
    ]
    payload = build_payload(
        {"buy": candidates, "sell": candidates}, CUTOFF, "upbit", load_policy()
    )
    buy = {row["symbol"]: row for row in payload["buy"]}
    assert buy["A"]["buy_strength"] == "0"
    assert buy["A"]["reduce_basis"] is None
    assert buy["A"]["data_readiness"] == 1 / 8
    assert buy["A"]["pending_news"] == 2
    assert buy["C"]["buy_strength"] is None
    assert buy["C"]["data_readiness"] == 0
    assert payload["sell"][0]["reduce_basis"] == "1"


@pytest.mark.parametrize("legacy", [False, True])
def test_bar_replay_uses_captured_current_version(legacy):
    from app.services.candidate_scoring.inputs import _bar_version

    original = CUTOFF - timedelta(hours=1)
    captured = CUTOFF + timedelta(hours=1)
    concurrent = captured + timedelta(hours=1)
    row = {
        "close": Decimal(20),
        "ingested_at": captured,
        "first_received_at": None if legacy else original,
    }
    log = [
        {
            "observed_at": concurrent,
            "prev_ingested_at": captured,
            "new_close": Decimal(30),
            "prev_close": Decimal(20),
        },
        {
            "observed_at": captured,
            "prev_ingested_at": original,
            "new_close": Decimal(20),
            "prev_close": Decimal(10),
        },
    ]
    assert _bar_version(row, log, ("close",), CUTOFF) == (
        {"close": Decimal(10)},
        original,
    )


def test_unproven_pending_news_coverage_keeps_readiness_unknown():
    candidates = [Candidate("A", {}, pending_news=None)]
    payload = build_payload(
        {"buy": candidates, "sell": candidates}, CUTOFF, "upbit", load_policy()
    )
    assert payload["buy"][0]["pending_news"] is None
    assert payload["buy"][0]["data_readiness"] is None


@pytest.mark.asyncio
async def test_list_runs_returns_recent_metadata_without_board_payloads():
    from uuid import UUID

    from app.services.candidate_scoring.runs import list_runs

    cutoff = datetime(2026, 11, 30, tzinfo=UTC)
    row = {
        "id": UUID("11111111-1111-1111-1111-111111111111"),
        "market": "kr",
        "venue": "KRX",
        "session": "regular",
        "cutoff_at": cutoff,
        "stored_at": cutoff,
        "policy_version": "fixture-v1",
    }
    result = SimpleNamespace(
        mappings=lambda: SimpleNamespace(all=lambda: [row]),
    )
    db = SimpleNamespace(execute=AsyncMock(return_value=result))

    runs = await list_runs(db, "kr")

    assert runs == [
        {
            "run_id": str(row["id"]),
            "market": "kr",
            "venue": "KRX",
            "session": "regular",
            "cutoff_at": cutoff.isoformat(),
            "stored_at": cutoff.isoformat(),
            "policy_version": "fixture-v1",
        }
    ]
    assert db.execute.await_args.args[1] == {"market": "kr", "limit": 100}
