"""Exercise the HTTP routes against the pinned consumer contract."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import jsonschema
import pytest
import pytest_asyncio
import yaml
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from referencing import Registry, Resource
from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from app.core.config import settings
from app.core.db import get_db
from app.middleware.auth import AuthMiddleware
from app.routers.candidate_scoring import PATH, router

CONTRACT = Path(__file__).resolve().parents[2] / "contracts/candidate-scoring/v1"
RUN_ID = UUID("11111111-1111-4111-8111-111111111111")
CUTOFF = datetime(2026, 11, 30, 5, tzinfo=UTC)
RUNS = f"{PATH}/runs"
RUN = f"{RUNS}/{RUN_ID}"
SYMBOL = f"{RUN}/symbols/123456"
ROUTES = [
    (f"{RUNS}?market=kr&limit=1", f"{RUNS}", "run_page"),
    (RUN, f"{RUNS}/{{run_id}}", "run"),
    (SYMBOL, f"{RUNS}/{{run_id}}/symbols/{{symbol}}", "symbol"),
]
TOKEN = {"X-Candidate-Scoring-Read-Token": "synthetic-token"}

META = {
    "id": RUN_ID,
    "market": "kr",
    "venue": "KRX",
    "session": "regular",
    "cutoff_at": CUTOFF,
    "stored_at": CUTOFF + timedelta(minutes=1),
}
ROW = {
    "symbol": "123456",
    "rank": 1,
    "buy_strength": "1/2",
    "reduce_basis": None,
    "data_readiness": 0.8,
    "pending_news": 1,
    "exclusion": None,
    "market_risk": None,
    "market_risk_state": "unknown",
    "factors": {
        "momentum": {
            "observation": {
                "value": "0.010000000000000001",
                "source": "synthetic",
                "event_at": CUTOFF.isoformat(),
                "first_observed_at": CUTOFF.isoformat(),
            },
            "percentile": "1/3",
            "reason": None,
        },
        "flow": {"observation": None, "percentile": None, "reason": "missing_data"},
    },
}
PLAN = {
    "symbol": "123456",
    "plan_version": 2,
    "state": "watch",
    "reason_code": "missing_bars",
    "rationale_codes": [],
    "quote_currency": "KRW",
    "buy_limit_price": None,
    "buy_max_price": None,
    "quantity": None,
    "notional": None,
    "sell_target_price": None,
    "stop_price": None,
    "invalidation_price": None,
    "valid_until": None,
    "budget": Decimal("10000.010000000000"),
    "budget_source": "default",
    "data_cutoff": CUTOFF,
    "last_bar_at": None,
    "mock_only": True,
    "atr": None,
    "support_price": None,
    "resistance_price": None,
    "reason_detail": None,
    "input_sha256": "1" * 64,
    "rules_version": "synthetic-level-v1",
    "observed_at": CUTOFF,
}


class StoredScoringDB:
    """Route fixture for the database boundary. Records transaction and bound SQL."""

    def __init__(self):
        self.entered = 0
        self.active = False
        self.statements = []
        self.plan = PLAN
        self.available = True
        self.plan_committed_at = CUTOFF
        self.market = "kr"
        self.checkout_error = None
        self.payload = None
        self.counts = {}
        self.plan_symbol = None

    def in_transaction(self):
        return self.active

    @asynccontextmanager
    async def begin(self):
        assert not self.active
        self.active = True
        try:
            yield
        finally:
            self.active = False

    async def scalar(self, statement):
        assert self.active
        assert str(statement).strip().startswith("SELECT to_regclass")
        return self.available

    async def execute(self, statement, params=None):
        assert self.active
        sql = " ".join(str(statement).split())
        self.statements.append(sql)
        if sql.startswith("SET TRANSACTION"):
            assert sql == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"
            if self.checkout_error is not None:
                raise self.checkout_error
            return None
        assert sql.startswith("SELECT ")
        if sql.startswith("SELECT set_config"):
            assert params == {"ms": "8000"}
            return None
        if "jsonb_array_length" in sql:
            assert "ORDER BY cutoff_at DESC, stored_at DESC, id DESC" in sql
            assert params["market"] == "kr"
            summary = {
                **{k: v for k, v in META.items() if k != "id"},
                "run_id": RUN_ID,
                "policy_version": "synthetic-v1",
                "buy_count": 2,
                "sell_count": 1,
                **self.counts,
            }
            older = {
                **summary,
                "run_id": UUID("22222222-2222-4222-8222-222222222222"),
                "cutoff_at": CUTOFF - timedelta(days=1),
            }
            rows = [summary, older][params["offset"] :][: params["limit"]]
            return SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: rows))
        symbol = self.plan_symbol or (
            "BTCUSDT" if self.market == "binance" else "123456"
        )
        if "FROM public.level_plans" in sql:
            assert params == {"market": self.market, "symbol": symbol, "cutoff": CUTOFF}
            for column in (
                "b.cutoff_at",
                "data_cutoff",
                "b.observed_at",
            ):
                assert f"{column} <= :cutoff" in sql
            plan = {**self.plan, "symbol": symbol} if self.plan else None
            if (
                "pg_xact_commit_timestamp(level_plans.xmin) <= :cutoff" in sql
                and self.plan_committed_at > params["cutoff"]
            ):
                plan = None
            return SimpleNamespace(
                first=lambda: SimpleNamespace(**plan) if plan else None
            )
        assert "FROM review.candidate_scoring_runs" in sql
        data = {
            **META,
            "market": self.market,
            "venue": "BINANCE" if self.market == "binance" else META["venue"],
            "payload": self.payload
            or {
                "policy_version": "synthetic-v1",
                "buy": [{**ROW, "symbol": symbol}, {**ROW, "symbol": "654321"}],
                "sell": [
                    {
                        **ROW,
                        "symbol": symbol,
                        "rank": None,
                        "buy_strength": None,
                        "pending_news": None,
                        "data_readiness": None,
                    }
                ],
            },
        }
        row = data if params["id"] == RUN_ID else None
        return SimpleNamespace(
            mappings=lambda: SimpleNamespace(one_or_none=lambda: row)
        )


@pytest_asyncio.fixture
async def scoring_http(monkeypatch):
    monkeypatch.setattr(settings, "candidate_scoring_enabled", True)
    monkeypatch.setattr(settings, "candidate_scoring_read_token", "synthetic-token")
    db = StoredScoringDB()
    app = FastAPI()
    app.add_middleware(AuthMiddleware)
    app.include_router(router)

    async def session():
        db.entered += 1
        yield db

    app.dependency_overrides[get_db] = session
    async with AsyncClient(
        transport=ASGITransport(app=app, root_path="/mount"),
        base_url="http://test",
        cookies={"session": "synthetic-session"},
    ) as client:
        yield client, db


def validate(path, status, body):
    spec = yaml.safe_load((CONTRACT / "openapi.yaml").read_text())
    assert spec["security"] == [{"CandidateScoringReadToken": []}]
    assert spec["components"]["securitySchemes"]["CandidateScoringReadToken"] == {
        "type": "apiKey",
        "in": "header",
        "name": "X-Candidate-Scoring-Read-Token",
    }
    uri = "urn:candidate-scoring:v1"
    registry = Registry().with_resource(
        uri,
        Resource.from_contents(
            {"$schema": "https://json-schema.org/draft/2020-12/schema", **spec}
        ),
    )
    schema = spec["paths"][path]["get"]["responses"][str(status)]["content"][
        "application/json"
    ]["schema"]
    if "$ref" in schema:
        schema = {"$ref": uri + schema["$ref"]}
    jsonschema.Draft202012Validator(
        schema,
        registry=registry,
        format_checker=jsonschema.Draft202012Validator.FORMAT_CHECKER,
    ).validate(body)


@pytest.mark.asyncio
@pytest.mark.parametrize("url,path,example", ROUTES)
async def test_http_response_matches_contract(scoring_http, url, path, example):
    client, db = scoring_http
    response = await client.get("/mount" + url, headers=TOKEN)
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    assert db.statements[0].startswith("SET TRANSACTION")
    assert db.statements[1].startswith("SELECT set_config")
    assert not db.active
    body = response.json()
    validate(path, 200, body)
    assert body == yaml.safe_load(
        (CONTRACT / "examples" / f"{example}.yaml").read_text()
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("url,path,_example", ROUTES)
@pytest.mark.parametrize(
    "enabled,configured,headers,status",
    [
        (False, "synthetic-token", TOKEN, 404),
        (True, "", TOKEN, 403),
        (True, "synthetic-token", {}, 403),
        (True, "synthetic-token", {"X-Candidate-Scoring-Read-Token": "wrong"}, 401),
    ],
)
async def test_gate_and_token_before_db(
    scoring_http, monkeypatch, url, path, _example, enabled, configured, headers, status
):
    client, db = scoring_http
    monkeypatch.setattr(settings, "candidate_scoring_enabled", enabled)
    monkeypatch.setattr(settings, "candidate_scoring_read_token", configured)
    response = await client.get("/mount" + url, headers=headers)
    assert response.status_code == status
    validate(path, status, response.json())
    assert db.entered == 0


@pytest.mark.asyncio
async def test_next_page_and_missing_resources(scoring_http):
    client, _ = scoring_http
    page = await client.get(f"/mount{RUNS}?market=kr&limit=1&offset=1", headers=TOKEN)
    assert page.status_code == 200
    assert page.json()["runs"][0]["run_id"] == "22222222-2222-4222-8222-222222222222"
    assert page.json()["next_offset"] is None
    for path in (
        f"{RUNS}/22222222-2222-4222-8222-222222222222",
        f"{RUN}/symbols/000000",
    ):
        response = await client.get("/mount" + path, headers=TOKEN)
        assert response.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("available", [False, True])
async def test_missing_level_plan_preserves_unknown(scoring_http, available):
    client, db = scoring_http
    db.available = available
    db.plan = None
    response = await client.get("/mount" + SYMBOL, headers=TOKEN)
    assert response.status_code == 200
    body = response.json()
    assert body["level_plan"] is None
    assert body["level_plan_reason"] == (
        "no_plan_proven_at_cutoff" if available else "source_unavailable"
    )
    validate(ROUTES[-1][1], 200, body)


@pytest.mark.asyncio
async def test_plan_committed_after_cutoff_is_omitted(scoring_http):
    client, db = scoring_http
    db.plan_committed_at = CUTOFF + timedelta(seconds=1)
    response = await client.get("/mount" + SYMBOL, headers=TOKEN)
    assert response.status_code == 200
    assert response.json()["level_plan"] is None
    assert response.json()["level_plan_reason"] == "no_plan_proven_at_cutoff"


@pytest.mark.asyncio
async def test_binance_futures_symbol_does_not_attach_spot_plan(scoring_http):
    client, db = scoring_http
    db.market = "binance"
    response = await client.get(f"/mount{RUN}/symbols/BTCUSDT", headers=TOKEN)
    assert response.status_code == 200
    assert response.json()["level_plan"] is None
    assert response.json()["level_plan_reason"] == "plan_product_unsupported"
    assert not any("FROM public.level_plans" in sql for sql in db.statements)
    validate(ROUTES[-1][1], 200, response.json())


@pytest.mark.asyncio
async def test_pool_checkout_timeout_returns_sanitized_503(scoring_http):
    client, db = scoring_http
    db.checkout_error = PoolTimeoutError("synthetic internal pool details")
    response = await client.get("/mount" + RUN, headers=TOKEN)
    assert response.status_code == 503
    assert response.json() == {"detail": "Candidate scoring storage unavailable"}
    assert not db.active
    validate(ROUTES[1][1], 503, response.json())


def _v4_payload():
    from app.services.candidate_scoring.policy import load_policy
    from app.services.candidate_scoring.ranking import Candidate, Observation
    from app.services.candidate_scoring.runs import build_payload

    known = CUTOFF - timedelta(hours=1)

    def priced(value):
        return {
            name: Observation(Decimal(value), known, known, "synthetic")
            for name in (
                "momentum",
                "distance_to_support",
                "rsi",
                "volatility",
                "turnover",
            )
        }

    return build_payload(
        {
            "buy": [Candidate("654321", priced(2)), Candidate("223344", priced(1))],
            "sell": [Candidate("123456", priced(1))],
            "cash_raising": [Candidate("459580", priced(5))],
        },
        CUTOFF,
        "kr",
        load_policy(),
        {
            "holdings": "snapshot_available",
            "holdings_oldest_observed_at": known.isoformat(),
        },
    )


@pytest.mark.asyncio
async def test_split_boards_match_contract(scoring_http):
    client, db = scoring_http
    db.payload = _v4_payload()
    db.counts = {"cash_raising_count": 1, "futures_close_count": 0}
    response = await client.get("/mount" + RUN, headers=TOKEN)
    assert response.status_code == 200
    body = response.json()
    validate(ROUTES[1][1], 200, body)
    assert [row["symbol"] for row in body["boards"]["cash_raising"]] == ["459580"]
    funding = body["boards"]["cash_raising"][0]
    assert funding["rank"] == 1
    assert funding["funding_priority"] == "5"
    assert funding["reduce_basis_unknown_reason"] is None
    assert body["boards"]["futures_short"] == []
    assert body["board_states"]["cash_raising"] == {
        "state": "ranked",
        "reason": None,
        "ranked_buy_candidates": 2,
    }
    assert body["board_states"]["futures_close"]["state"] == "not_applicable"

    db.plan_symbol = "459580"
    parking = await client.get(f"/mount{RUN}/symbols/459580", headers=TOKEN)
    assert parking.status_code == 200
    validate(ROUTES[-1][1], 200, parking.json())
    assert parking.json()["boards"]["buy"] == []
    assert parking.json()["boards"]["sell"] == []

    page = await client.get(f"/mount{RUNS}?market=kr&limit=1", headers=TOKEN)
    validate(ROUTES[0][1], 200, page.json())
    assert page.json()["runs"][0]["board_counts"] == {
        "buy": 2,
        "sell": 1,
        "cash_raising": 1,
        "futures_close": 0,
        "futures_short": None,
    }
