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
from app.routers import candidate_scoring
from app.routers.candidate_scoring import PATH, router
from app.services.candidate_outcomes import readers as outcome_readers
from tests.services.candidate_scoring.upbit_add_on_fixture import (
    build_upbit_run,
    loss_cut,
)

CONTRACT = Path(__file__).resolve().parents[2] / "contracts/candidate-scoring/v1"
RUN_ID = UUID("11111111-1111-4111-8111-111111111111")
CUTOFF = datetime(2026, 11, 30, 5, tzinfo=UTC)
RUNS = f"{PATH}/runs"
RUN = f"{RUNS}/{RUN_ID}"
OUTCOMES = f"{PATH}/plan-outcomes"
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
    # hk 7900: a row stored with the per-row provisional verdicts.
    "provisional_factors": {
        "event_direction": {
            "state": "used",
            "reason": None,
            "value": "1",
            "weight": "0.5",
            "source": "analyst_action",
            "label": "점수 반영 · 미검증",
        },
        "rsi_5m": {
            "state": "unused",
            "reason": "time_unproven",
            "value": None,
            "weight": None,
            "source": None,
            "label": None,
        },
    },
}
# A row stored before hk 7900 has no provisional_factors key.
LEGACY_ROW = {key: value for key, value in ROW.items() if key != "provisional_factors"}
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

#: A held symbol's basis as the producer stores it in the plan inputs (hk 8024).
HELD = {
    "decision": "reduce",
    "reason": None,
    "table": {
        "cost_bps": "25",
        "min_net_return": "0.02",
        "max_slippage_bps": "100",
        "prior_high_bars": "20",
    },
    "quantity": {
        "held": "120",
        "accounts": [{"account_ref": "kis:0123456789abcdef", "quantity": "120"}],
        "reserved_sell": "0",
        "reservation_state": "known",
        "reservation_reason": None,
        "planned": None,
    },
    "take_profit": None,
    "stop": None,
    "thesis": None,
}


def _derived_row(
    symbol: str = "123456",
    *,
    side: str = "buy",
    row_kind: str | None = None,
    board: str | None = "default",
    **extra,
) -> dict:
    """One ``level_plans`` row as the run-derived read selects it (hk 8541)."""
    return {
        **PLAN,
        "symbol": symbol,
        "id": 90001,
        "batch_id": 4101,
        "market": "kr",
        "rules_version": PLAN["rules_version"],
        "observed_at": PLAN["observed_at"],
        "batch_cutoff_at": CUTOFF,
        "scoring_run_id": str(RUN_ID),
        "side": side,
        "horizon": "short",
        "session": "krx_regular",
        "venue": "KRX",
        "account_type": "mock",
        "rule_version": "level-plan-v2-rule-1",
        "trigger_kind": None,
        "trigger_params": None,
        "price_method": None,
        "price_lower": None,
        "price_upper": None,
        "price_params": None,
        "judgement": None,
        "thesis_state": None,
        "next_review_date": None,
        "scoring_row_kind": row_kind,
        # A plan records the board it came from; "default" is that board's side.
        "scoring_board": ("sell" if side == "reduce" else "buy")
        if board == "default"
        else board,
        "held": None,
        **extra,
    }


class AttributeMapping(dict):
    __getattr__ = dict.__getitem__


class FixtureStream:
    def __init__(self, records):
        self.records = records

    def mappings(self):
        return self

    def yield_per(self, size):
        assert size == 256
        return self

    async def __aiter__(self):
        for record in self.records:
            yield record

    async def close(self):
        pass


class StoredScoringDB:
    """Route fixture for the database boundary. Records transaction and bound SQL."""

    def __init__(self):
        self.outcome_plan_ids = [812]
        # hk 7974: the newest batch; a newer one lands after the first page.
        self.outcome_batch_id = 41
        # hk 8468: scoring runs behind the cohort and their order evidence.
        self.candidate_runs = []
        self.candidate_plans = []
        self.mock_legs = []
        self.fill_bars = []
        self.older_batches = {}
        self.read_batch = None
        self.outcome_params = []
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
        self.catalog = {"123456": "가상전자"}
        # hk 7906: the plans built from this scoring run, one row per plan.
        self.derived_plans: list[dict] = [_derived_row()]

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

    @asynccontextmanager
    async def begin_nested(self):
        assert self.active
        yield

    def _candidate_answer(self, statement):
        answers = {
            outcome_readers._BATCH_RUNS: [{"run_id": str(RUN_ID)}],
            outcome_readers._RUNS: self.candidate_runs,
            outcome_readers._PLANS: self.candidate_plans,
            outcome_readers._PLAN_RUNS: [{"run_id": str(RUN_ID)}],
            outcome_readers._SIBLINGS: [
                {
                    "id": plan["plan_id"],
                    "symbol": plan["symbol"],
                    "plan_version": plan["plan_version"],
                }
                for plan in self.candidate_plans
            ],
            outcome_readers._MOCK_LEGS: self.mock_legs,
            outcome_readers._INTENT_CHILDREN: [],
            outcome_readers._LIVE_STRATEGIES: [],
            outcome_readers._KR_FILL_BARS: self.fill_bars,
        }
        for known, rows in answers.items():
            if statement is known:
                return SimpleNamespace(
                    mappings=lambda rows=rows: SimpleNamespace(all=lambda: rows)
                )
        return None

    async def scalar(self, statement):
        assert self.active
        assert str(statement).strip().startswith("SELECT to_regclass")
        return self.available

    async def scalars(self, statement, params):
        assert self.active
        sql = " ".join(str(statement).split())
        self.statements.append(sql)
        assert "LIMIT :cohort_probe_limit" in sql
        assert params["cohort_probe_limit"] == 301
        assert params["market"] == "kr"
        self.outcome_params.append(params)
        if params["latest_only"]:
            assert params["start_date"] is None and params["end_date"] is None
            assert params["batch_id"] is None
        elif params["batch_id"] is None:
            assert params["start_date"].isoformat() == "2026-12-01"
            assert params["end_date"].isoformat() == "2026-12-01"
        self.read_batch = (
            self.outcome_batch_id if params["batch_id"] is None else params["batch_id"]
        )
        return SimpleNamespace(all=lambda: self._batch_plan_ids())

    def _batch_plan_ids(self):
        if self.read_batch == self.outcome_batch_id:
            return self.outcome_plan_ids
        return self.older_batches[self.read_batch]

    async def stream(self, statement, params):
        assert self.active
        self.statements.append(str(statement))
        plan_ids = self._batch_plan_ids()
        assert params["plan_ids"] == plan_ids
        assert params["segments"] == ["KRX_REGULAR"]
        day = datetime(2026, 12, 1, 1, tzinfo=UTC)
        base = {
            "id": 812,
            "batch_id": self.read_batch,
            "window_start": day,
            "covered_until": None,
            "state": "active",
            "side": "buy",
            "cutoff_at": day,
            "reason_code": None,
            "unreconciled_close": False,
            "symbol": "123456",
            "mock_only": True,
            "valid_until": day + timedelta(hours=5),
            "scoring_run_id": str(RUN_ID),
            "board": "buy",
            "rank": 3,
            "buy_limit_price": Decimal(100),
            "sell_target_price": Decimal(110),
            "stop_price": Decimal(90),
            "invalidation_price": Decimal(95),
            "volume": Decimal(1),
        }
        records = []
        # Every minute of the continuous KRX session is stored, so the first
        # event is provable; the minute at 03 touches and the one at 61 hits.
        quiet = (101, 102)
        for minute, low, high in [
            (minute, *{3: (99, 102), 61: (98, 111)}.get(minute, quiet))
            for minute in range(62)
        ]:
            start = day + timedelta(minutes=minute)
            records.append(
                AttributeMapping(
                    **base,
                    start=start,
                    received_at=start + timedelta(minutes=1),
                    low=Decimal(low),
                    high=Decimal(
                        110
                        if minute == 2 and getattr(self, "target_first", False)
                        else high
                    ),
                    close=Decimal(100),
                )
            )
        return FixtureStream(
            [
                AttributeMapping(record, id=plan_id)
                for plan_id in plan_ids
                for record in records
            ]
        )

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
        answer = self._candidate_answer(statement)
        if answer is not None:
            return answer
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
                **{
                    key: (self.payload or {}).get(key)
                    for key in (
                        "price_basis_at",
                        "price_basis",
                        "price_basis_reason",
                        "trigger",
                    )
                },
                **self.counts,
            }
            older = {
                **summary,
                "run_id": UUID("22222222-2222-4222-8222-222222222222"),
                "cutoff_at": CUTOFF - timedelta(days=1),
            }
            rows = [summary, older][params["offset"] :][: params["limit"]]
            return SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: rows))
        if "has_receipts" in sql:
            # hk 8012: the market's latest run, with its input-receipt evidence.
            assert params == {"market": self.market}
            row = {
                "id": RUN_ID,
                "session": META["session"],
                "cutoff_at": META["cutoff_at"],
                "stored_at": META["stored_at"],
                "price_basis_at": None,
                "price_basis_reason": None,
                "has_receipts": True,
                "last_input_received_at": (CUTOFF - timedelta(minutes=2)).isoformat(),
            }
            return SimpleNamespace(
                mappings=lambda: SimpleNamespace(one_or_none=lambda: row)
            )
        if "FROM review.candidate_scoring_attempts" in sql:
            assert params["market"] == self.market
            row = {
                "id": UUID("33333333-3333-4333-8333-333333333333"),
                "market": self.market,
                "trigger_kind": "schedule",
                "cutoff_at": CUTOFF + timedelta(minutes=5),
                "started_at": CUTOFF + timedelta(minutes=5, seconds=1),
                "finished_at": CUTOFF + timedelta(minutes=5, seconds=3),
                "outcome": "failed",
                "failure_reason": "build_error",
                "exception_class": "DataError",
                "run_id": None,
            }
            return SimpleNamespace(
                mappings=lambda: SimpleNamespace(one_or_none=lambda: row)
            )
        symbol = self.plan_symbol or (
            "BTCUSDT" if self.market == "binance" else "123456"
        )
        if "scoring_run_id" in sql:
            # Plans for this run: both sides, newest first per (symbol, side).
            assert "level_plans.inputs->>'scoring_run_id' = :run_id" in sql
            assert "COALESCE(level_plans.side, 'buy')" in sql
            assert params["run_id"] == str(RUN_ID)
            rows = [
                SimpleNamespace(**plan)
                for plan in self.derived_plans
                if plan["symbol"] in params["symbols"]
            ]
            return SimpleNamespace(all=lambda: rows)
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
        if any(
            f"FROM public.{catalog}" in sql
            for catalog in (
                "kr_symbol_universe",
                "us_symbol_universe",
                "upbit_symbol_universe",
                "crypto_instruments",
            )
        ):
            assert params["symbols"] == sorted(set(params["symbols"]))
            rows = [
                {"symbol": symbol, "name": self.catalog[symbol]}
                for symbol in params["symbols"]
                if symbol in self.catalog
            ]
            return SimpleNamespace(mappings=lambda: rows)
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


def _example_payload():
    known = "2026-11-27T22:15:00+00:00"
    holdings = {
        "holdings_accounts": {
            "kis:0123456789abcdef": {"state": "ok", "last_good_snapshot_at": known},
            "toss:fedcba9876543210": {
                "state": "confirmed_empty",
                "last_good_snapshot_at": "2026-11-27T22:15:02+00:00",
            },
        },
        "excluded_holdings_accounts": {"kis:0000000000000000": "retired"},
        "missing_holdings_accounts": [],
    }
    return {
        "policy_version": "synthetic-v1",
        "buy": [ROW, {**LEGACY_ROW, "symbol": "654321"}],
        "sell": [
            {
                **LEGACY_ROW,
                "rank": None,
                "buy_strength": None,
                "pending_news": None,
                "data_readiness": None,
                "holdings_snapshot_state": "snapshot_available",
                "holdings_oldest_observed_at": known,
                "holdings_snapshot_stale": False,
            }
        ],
        "cash_raising": [],
        "futures_close": [],
        "futures_short": [],
        "board_states": {
            "buy": {"state": "ranked", "reason": None},
            "sell": {"state": "empty", "reason": "no_ranked_candidates", **holdings},
            "cash_raising": {
                "state": "empty",
                "reason": "no_cash_raising_candidates",
                "ranked_buy_candidates": 2,
                **holdings,
            },
            "futures_close": {"state": "not_applicable", "reason": None},
            "futures_short": {"state": "not_applicable", "reason": None},
        },
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("url,path,example", ROUTES)
async def test_http_response_matches_contract(scoring_http, url, path, example):
    client, db = scoring_http
    if example != "run_page":
        db.payload = _example_payload()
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
    "trigger",
    [
        {"kind": "schedule"},
        {
            "kind": "change",
            "sources": ["research.kr_candles_1m"],
            "symbols": 1,
            "base_run_id": "33333333-3333-4333-8333-333333333333",
        },
    ],
)
async def test_trigger_is_exposed_in_scoring_reads(
    scoring_http, url, path, _example, trigger
):
    client, db = scoring_http
    db.payload = {**_example_payload(), "trigger": trigger}
    response = await client.get("/mount" + url, headers=TOKEN)
    assert response.status_code == 200
    body = response.json()
    validate(path, 200, body)
    assert (body["runs"][0] if "runs" in body else body)["trigger"] == trigger


@pytest.mark.asyncio
@pytest.mark.parametrize("url,path,_example", [*ROUTES, (OUTCOMES, OUTCOMES, "")])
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
    assert funding["factors"]["turnover"]["usage"] == "used"
    assert body["price_basis_at"] == "2026-11-30T04:00:00Z"
    assert body["price_basis"] == "latest_price_factor_bar"
    assert body["price_basis_reason"] is None
    assert body["boards"]["sell"][0]["name"] == "가상전자"
    assert funding["funding_priority"] == "5"
    assert funding["reduce_basis_unknown_reason"] is None
    assert body["boards"]["futures_short"] == []
    assert body["board_states"]["cash_raising"] == {
        "state": "ranked",
        "reason": None,
        "ranked_buy_candidates": 2,
        "holdings_accounts": None,
        "excluded_holdings_accounts": None,
        "missing_holdings_accounts": None,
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
    assert page.json()["runs"][0]["price_basis_at"] == body["price_basis_at"]
    assert page.json()["runs"][0]["board_counts"] == {
        "buy": 2,
        "sell": 1,
        "cash_raising": 1,
        "futures_close": 0,
        "futures_short": None,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("market", "symbol", "name", "query"),
    [
        ("kr", "005930", "삼성전자", "kr_symbol_universe"),
        ("us", "BRK.B", "Berkshire Hathaway", "us_symbol_universe"),
        ("upbit", "KRW-BTC", "비트코인", "upbit_symbol_universe"),
        ("binance", "BTCUSDT", "BTC", "crypto_instruments"),
    ],
)
async def test_symbol_detail_catalog_label(scoring_http, market, symbol, name, query):
    client, db = scoring_http
    db.market = market
    db.plan_symbol = symbol
    db.catalog = {symbol: name}
    response = await client.get(f"/mount{RUN}/symbols/{symbol}", headers=TOKEN)
    assert response.status_code == 200
    body = response.json()
    validate(ROUTES[-1][1], 200, body)
    assert body["name"] == body["boards"]["buy"][0]["name"] == name
    assert body["name_reason"] is None
    assert sum(f"FROM public.{query}" in sql for sql in db.statements) == 1


@pytest.mark.asyncio
async def test_stale_source_usage_reaches_the_board_without_changing_readiness(
    scoring_http, monkeypatch
):
    from app.services.candidate_scoring import non_price
    from app.services.candidate_scoring.policy import load_policy
    from app.services.candidate_scoring.ranking import Candidate
    from app.services.candidate_scoring.runs import build_payload

    aged = CUTOFF - timedelta(days=35)
    symbol = "123456"
    values = {symbol: {}}

    async def fetch(_db, query, _params):
        if "consensus_estimates" in query:
            return [
                {
                    "symbol": symbol,
                    "fetched_at": at,
                    "created_at": at,
                    "value_text": value,
                }
                for at, value in ((aged, "20"), (aged - timedelta(days=1), "10"))
            ]
        if "public.market_events" in query:
            return [
                {
                    "symbol": symbol,
                    "published_at": aged,
                    "observed_at": aged,
                    "updated_at": aged,
                    "event_date": aged.date(),
                    "category": "filing",
                    "direction": "positive",
                    "source": "dart",
                }
            ]
        if "DISTINCT ON (l.symbol)" in query:
            return [
                {
                    "symbol": symbol,
                    "direction": "positive",
                    "published_at": aged,
                    "observed_at": aged,
                    "feed_source": "fixture",
                }
            ]
        return []

    monkeypatch.setattr(non_price, "_fetch", fetch)
    await non_price.add_non_price(None, "kr", CUTOFF, values)
    client, db = scoring_http
    db.payload = build_payload(
        {"buy": [Candidate(symbol, values[symbol])]}, CUTOFF, "kr", load_policy()
    )
    response = await client.get("/mount" + RUN, headers=TOKEN)
    assert response.status_code == 200
    body = response.json()
    validate(ROUTES[1][1], 200, body)
    row = body["boards"]["buy"][0]
    assert row["data_readiness"] == "0.0"
    for name in ("consensus_revision", "disclosure_direction", "news_direction"):
        assert row["factors"][name] == {
            "observation": None,
            "percentile": None,
            "reason": "missing",
            "usage": "present_but_stale",
            "usage_reason": None,
            "validation_state": "validated",
        }
    assert row["factors"]["turnover"]["usage"] == "missing"
    assert body["price_basis_reason"] == "no_used_price_factors"


@pytest.mark.asyncio
async def test_derived_plan_comes_from_the_run_not_the_cutoff(scoring_http):
    """hk 7906: a plan built after the run is derived evidence, not PIT."""
    client, db = scoring_http
    db.payload = _v4_payload()
    db.derived_plans = [_derived_row("654321")]
    # The point-in-time rule is unchanged: a plan committed after the cutoff is
    # still omitted there, while the run-derived plan is attached.
    db.plan_committed_at = CUTOFF + timedelta(seconds=1)

    response = await client.get("/mount" + RUN, headers=TOKEN)
    assert response.status_code == 200
    body = response.json()
    validate(ROUTES[1][1], 200, body)
    rows = {row["symbol"]: row for row in body["boards"]["buy"]}
    derived = rows["654321"]["derived_level_plan"]
    assert derived["scoring_run_id"] == str(RUN_ID)
    assert derived["derived_after_cutoff"] is True
    assert derived["symbol"] == "654321"
    assert rows["654321"]["derived_level_plan_reason"] is None
    assert rows["223344"]["derived_level_plan"] is None
    assert rows["223344"]["derived_level_plan_reason"] == "no_plan_for_run"
    # hk 8541: the sell row of a symbol with only a buy plan takes none.
    sell = next(item for item in body["boards"]["sell"] if item["symbol"] == "123456")
    assert sell["derived_level_plan"] is None
    assert sell["derived_level_plan_reason"] == "no_reduce_plan"

    db.plan_symbol = "654321"
    db.catalog = {"654321": "가상전자"}
    detail = await client.get(f"/mount{RUN}/symbols/654321", headers=TOKEN)
    assert detail.status_code == 200
    symbol_body = detail.json()
    validate(ROUTES[-1][1], 200, symbol_body)
    assert symbol_body["level_plan"] is None
    assert symbol_body["level_plan_reason"] == "no_plan_proven_at_cutoff"
    assert symbol_body["boards"]["buy"][0]["derived_level_plan"][
        "scoring_run_id"
    ] == str(RUN_ID)


@pytest.mark.asyncio
async def test_a_sell_row_never_takes_the_buy_plan(scoring_http):
    """hk 8541: the sell row of a symbol with only a buy plan takes none."""
    client, db = scoring_http
    db.payload = {
        **_example_payload(),
        "buy": [ROW],
        "sell": [{**ROW, "rank": None, "buy_strength": None}],
    }
    db.derived_plans = [_derived_row("123456")]

    response = await client.get("/mount" + RUN, headers=TOKEN)
    assert response.status_code == 200
    body = response.json()
    validate(ROUTES[1][1], 200, body)
    buy = next(row for row in body["boards"]["buy"] if row["symbol"] == "123456")
    sell = next(row for row in body["boards"]["sell"] if row["symbol"] == "123456")
    assert buy["derived_level_plan"]["side"] == "buy"
    assert buy["derived_level_plan_reason"] is None
    assert sell["derived_level_plan"] is None
    assert sell["derived_level_plan_reason"] == "no_reduce_plan"


@pytest.mark.asyncio
async def test_a_reduce_plan_serves_the_sell_row(scoring_http):
    """hk 8541/8024: the sell row gets its own reduce plan, the buy row its buy plan."""
    client, db = scoring_http
    db.payload = {
        **_example_payload(),
        "buy": [ROW],
        "sell": [{**ROW, "rank": None, "buy_strength": None}],
    }
    db.derived_plans = [
        _derived_row("123456", id=90002, batch_id=4101, plan_version=2),
        _derived_row(
            "123456",
            side="reduce",
            id=90003,
            batch_id=4102,
            plan_version=3,
            observed_at=CUTOFF + timedelta(hours=1),
            batch_cutoff_at=CUTOFF + timedelta(hours=1),
            state="active",
            reason_code=None,
            rationale_codes=["held_reduce"],
            sell_target_price=Decimal("10900"),
            stop_price=Decimal("9700"),
            quantity=Decimal("100"),
            notional=Decimal("1090000"),
            valid_until=CUTOFF + timedelta(days=7),
            trigger_kind="bid_target_or_stop",
            trigger_params={"target_price": "10900", "stop_price": "9700"},
            price_method="limit_at_bid",
            price_lower=Decimal("9610"),
            price_upper=Decimal("10900"),
            price_params={"stop_price": "9700", "max_slippage_bps": "100"},
            held=HELD,
        ),
    ]

    response = await client.get("/mount" + RUN, headers=TOKEN)
    assert response.status_code == 200
    body = response.json()
    validate(ROUTES[1][1], 200, body)
    buy = next(row for row in body["boards"]["buy"] if row["symbol"] == "123456")
    sell = next(row for row in body["boards"]["sell"] if row["symbol"] == "123456")

    assert buy["derived_level_plan"]["plan_id"] == 90002
    assert buy["derived_level_plan"]["side"] == "buy"

    reduce_plan = sell["derived_level_plan"]
    assert sell["derived_level_plan_reason"] is None
    assert reduce_plan["plan_id"] == 90003
    assert reduce_plan["batch_id"] == 4102
    assert reduce_plan["side"] == "reduce"
    assert reduce_plan["horizon"] == "short"
    assert reduce_plan["trigger"] == {
        "kind": "bid_target_or_stop",
        "params": {"target_price": "10900", "stop_price": "9700"},
    }
    assert reduce_plan["order_price"] == {
        "method": "limit_at_bid",
        "lower_bound": "9610",
        "upper_bound": "10900",
        "params": {"stop_price": "9700", "max_slippage_bps": "100"},
    }
    assert reduce_plan["held"] == HELD
    assert reduce_plan["long_horizon"] is None
    assert reduce_plan["sell_target_price"] == "10900"
    assert reduce_plan["stop_price"] == "9700"


@pytest.mark.asyncio
async def test_a_long_horizon_hold_row_serves_the_sell_row(scoring_http):
    """hk 8024: a reduce-side hold row carries its judgement and review date."""
    client, db = scoring_http
    db.payload = {
        **_example_payload(),
        "buy": [],
        "sell": [{**ROW, "rank": None, "buy_strength": None}],
    }
    db.derived_plans = [
        _derived_row(
            "123456",
            side="reduce",
            state="watch",
            reason_code="long_horizon_hold",
            rationale_codes=["long_horizon_hold"],
            horizon="long",
            judgement="hold",
            thesis_state="intact",
            next_review_date=datetime(2026, 12, 16, tzinfo=UTC).date(),
            held={**HELD, "decision": "hold"},
        )
    ]

    response = await client.get("/mount" + RUN, headers=TOKEN)
    assert response.status_code == 200
    body = response.json()
    validate(ROUTES[1][1], 200, body)
    plan = body["boards"]["sell"][0]["derived_level_plan"]
    assert plan["side"] == "reduce"
    assert plan["horizon"] == "long"
    assert plan["trigger"] is None
    assert plan["order_price"] is None
    assert plan["long_horizon"] == {
        "judgement": "hold",
        "thesis_state": "intact",
        "next_review_date": "2026-12-16",
    }
    assert plan["held"]["decision"] == "hold"


@pytest.mark.asyncio
async def test_boards_without_a_plan_producer_report_not_applicable(scoring_http):
    """hk 8541: no plan exists for a cash-raising or futures row, by design."""
    client, db = scoring_http
    db.payload = {
        **_example_payload(),
        "buy": [ROW],
        "sell": [],
        "cash_raising": [{**ROW, "symbol": "459580"}],
        "futures_close": [{**ROW, "symbol": "BTCUSDT"}],
        "futures_short": [{**ROW, "symbol": "ETHUSDT"}],
    }
    # A plan exists for the cash-raising symbol and is still not attached.
    db.derived_plans = [_derived_row("459580")]

    response = await client.get("/mount" + RUN, headers=TOKEN)
    assert response.status_code == 200
    body = response.json()
    validate(ROUTES[1][1], 200, body)
    for board in ("cash_raising", "futures_close", "futures_short"):
        row = body["boards"][board][0]
        assert row["derived_level_plan"] is None
        assert row["derived_level_plan_reason"] == "not_applicable_board"


@pytest.mark.asyncio
async def test_a_plan_from_another_row_kind_is_not_attached(scoring_http):
    """hk 8541/8079: a buy plan built for add_on does not serve a new_entry row."""
    client, db = scoring_http
    db.payload = {**_example_payload(), "buy": [{**ROW, "row_kind": "new_entry"}]}
    db.derived_plans = [_derived_row("123456", row_kind="add_on")]

    response = await client.get("/mount" + RUN, headers=TOKEN)
    assert response.status_code == 200
    body = response.json()
    validate(ROUTES[1][1], 200, body)
    row = body["boards"]["buy"][0]
    assert row["derived_level_plan"] is None
    assert row["derived_level_plan_reason"] == "no_plan_for_row"

    db.derived_plans = [_derived_row("123456", row_kind="new_entry")]
    response = await client.get("/mount" + RUN, headers=TOKEN)
    row = response.json()["boards"]["buy"][0]
    assert row["derived_level_plan"]["row_kind"] == "new_entry"
    assert row["derived_level_plan_reason"] is None

    # A run stored before the key existed has no row_kind; any buy plan serves it.
    db.payload = {**_example_payload(), "buy": [ROW]}
    db.derived_plans = [_derived_row("123456", row_kind="add_on")]
    response = await client.get("/mount" + RUN, headers=TOKEN)
    row = response.json()["boards"]["buy"][0]
    assert row["derived_level_plan"]["row_kind"] == "add_on"


@pytest.mark.asyncio
async def test_new_entry_row_takes_the_plan_and_add_on_row_takes_none(scoring_http):
    """hk 8594: the f4d79a48 shape. One symbol is on the buy board twice, once as
    a new entry and once as an add-on, and the only plan was built for the
    new entry. The add-on row must not show it."""
    client, db = scoring_http
    new_entry = {**ROW, "row_kind": "new_entry"}
    add_on = {**ROW, "row_kind": "add_on"}
    db.payload = {**_example_payload(), "buy": [new_entry, add_on]}
    db.derived_plans = [
        _derived_row("123456", row_kind="new_entry", account_type="live")
    ]

    response = await client.get("/mount" + RUN, headers=TOKEN)
    assert response.status_code == 200
    body = response.json()
    validate(ROUTES[1][1], 200, body)
    rows = {row["row_kind"]: row for row in body["boards"]["buy"]}
    plan = rows["new_entry"]["derived_level_plan"]
    assert plan["plan_id"] == 90001
    assert plan["account_type"] == "live"
    assert plan["scoring_board"] == "buy"
    assert plan["scoring_row_kind"] == "new_entry"
    assert rows["new_entry"]["derived_level_plan_reason"] is None
    assert rows["add_on"]["derived_level_plan"] is None
    assert rows["add_on"]["derived_level_plan_reason"] == "no_plan_for_row"


@pytest.mark.asyncio
async def test_a_plan_without_a_row_kind_serves_only_the_new_entry_row(scoring_http):
    """hk 8594: an old plan has no scoring_row_kind; it is a new-entry plan, and
    its new fields are null rather than guessed."""
    client, db = scoring_http
    db.payload = {
        **_example_payload(),
        "buy": [{**ROW, "row_kind": "add_on"}, {**ROW, "row_kind": "new_entry"}],
    }
    db.derived_plans = [_derived_row("123456", account_type=None, board=None)]

    response = await client.get("/mount" + RUN, headers=TOKEN)
    body = response.json()
    validate(ROUTES[1][1], 200, body)
    rows = {row["row_kind"]: row for row in body["boards"]["buy"]}
    plan = rows["new_entry"]["derived_level_plan"]
    assert plan["account_type"] is None
    assert plan["scoring_board"] is None
    assert plan["scoring_row_kind"] is None
    assert rows["add_on"]["derived_level_plan"] is None
    assert rows["add_on"]["derived_level_plan_reason"] == "no_plan_for_row"

    # A run stored before row kinds existed: the kindless row takes the plan.
    db.payload = {**_example_payload(), "buy": [ROW]}
    body = (await client.get("/mount" + RUN, headers=TOKEN)).json()
    assert body["boards"]["buy"][0]["derived_level_plan"]["plan_id"] == 90001


@pytest.mark.asyncio
async def test_a_plan_built_from_another_board_is_not_attached(scoring_http):
    """hk 8594: a buy-side plan whose recorded board is sell is not the buy
    row's plan."""
    client, db = scoring_http
    db.payload = {**_example_payload(), "buy": [{**ROW, "row_kind": "new_entry"}]}
    db.derived_plans = [_derived_row("123456", board="sell")]

    response = await client.get("/mount" + RUN, headers=TOKEN)
    row = response.json()["boards"]["buy"][0]
    assert row["derived_level_plan"] is None
    assert row["derived_level_plan_reason"] == "no_plan_for_row"


@pytest.mark.asyncio
async def test_run_and_symbol_detail_agree_on_the_derived_plan(scoring_http):
    """hk 8541: both reads return the same plan per (board, row)."""
    client, db = scoring_http
    db.payload = {
        **_example_payload(),
        "buy": [ROW],
        "sell": [{**ROW, "rank": None, "buy_strength": None}],
    }
    db.derived_plans = [
        _derived_row("123456", id=90002),
        _derived_row(
            "123456",
            side="reduce",
            id=90003,
            state="active",
            reason_code=None,
            rationale_codes=["held_reduce"],
            sell_target_price=Decimal("10900"),
            stop_price=Decimal("9700"),
            quantity=Decimal("100"),
            held=HELD,
        ),
    ]
    # The point-in-time read is unchanged: a plan committed after the cutoff is
    # still omitted there while both derived reads serve it.
    db.plan_committed_at = CUTOFF + timedelta(seconds=1)

    run_body = (await client.get("/mount" + RUN, headers=TOKEN)).json()
    symbol_body = (
        await client.get(f"/mount{RUN}/symbols/123456", headers=TOKEN)
    ).json()
    validate(ROUTES[1][1], 200, run_body)
    validate(ROUTES[-1][1], 200, symbol_body)

    for board in ("buy", "sell"):
        assert symbol_body["boards"][board] == run_body["boards"][board]
        assert symbol_body["boards"][board][0]["derived_level_plan"] is not None
    assert symbol_body["level_plan"] is None
    assert symbol_body["level_plan_reason"] == "no_plan_proven_at_cutoff"

    client, db = scoring_http
    db.available = False
    response = await client.get("/mount" + RUN, headers=TOKEN)
    assert response.status_code == 200
    body = response.json()
    validate(ROUTES[1][1], 200, body)
    row = body["boards"]["buy"][0]
    assert row["derived_level_plan"] is None
    assert row["derived_level_plan_reason"] == "source_unavailable"


@pytest.mark.asyncio
async def test_binance_rows_carry_no_derived_plan(scoring_http):
    client, db = scoring_http
    db.market = "binance"
    response = await client.get("/mount" + RUN, headers=TOKEN)
    assert response.status_code == 200
    body = response.json()
    validate(ROUTES[1][1], 200, body)
    row = body["boards"]["buy"][0]
    assert row["derived_level_plan"] is None
    assert row["derived_level_plan_reason"] == "plan_product_unsupported"
    assert not any("FROM public.level_plans" in sql for sql in db.statements)


def _filled_candidate(db):
    """One filled, one unplanned and one sell candidate behind plan 812."""
    day = datetime(2026, 12, 1, 1, tzinfo=UTC)
    factor = {
        "usage": "used",
        "observation": {
            "value": "1",
            "source": "synthetic",
            "event_at": "2026-11-30T06:30:00+00:00",
            "first_observed_at": "2026-11-30T11:00:00+00:00",
        },
    }
    db.candidate_runs = [
        {
            "id": RUN_ID,
            "session": "pre_regular",
            "cutoff_at": day - timedelta(hours=1),
            "payload": {
                "buy": [
                    {"symbol": "123456", "rank": 1, "factors": {"momentum": factor}},
                    {"symbol": "654321", "rank": 2, "factors": {}},
                ],
                "sell": [{"symbol": "123456", "rank": None, "factors": {}}],
            },
        }
    ]
    db.candidate_plans = [
        {
            "plan_id": 812,
            "batch_id": 41,
            "plan_version": 1,
            "symbol": "123456",
            "state": "active",
            "side": "buy",
            "account_type": "mock",
            "account": None,
            "reason_code": None,
            "mock_only": True,
            "valid_until": day + timedelta(hours=5),
            "buy_limit_price": Decimal(100),
            "sell_target_price": Decimal(110),
            "stop_price": Decimal(90),
            "quantity": Decimal(10),
            "rule_version": "synthetic-rule",
            "rationale_codes": [],
            "scoring_row_kind": None,
            "scoring_run_id": str(RUN_ID),
            "batch_observed_at": day + timedelta(seconds=30),
            "batch_cutoff_at": day,
        }
    ]
    db.mock_legs = [
        {
            "id": 71,
            "strategy_id": "level_plan.synthetic-rule",
            "venue": "kis_mock",
            "symbol": "123456",
            "side": "buy",
            "qty": Decimal(10),
            "status": "filled",
            "opened_at": day + timedelta(minutes=5, seconds=30),
            "entry_price": Decimal("100.5"),
            "broker_order_id": None,
            "meta": {
                "executor": "level_plan_mock",
                "leg": "entry",
                "plan_id": "812",
                "filled_qty": "10",
                "recorded_at": "2026-12-01T01:05:00+00:00",
                "fill_observed_at": "2026-12-01T01:05:30+00:00",
            },
        }
    ]
    bars = []
    for minute in range(6, 66):
        start = day + timedelta(minutes=minute)
        close = Decimal("101.505") if minute < 40 else Decimal("102.51")
        low = {10: Decimal("99.495"), 40: Decimal("98.49")}.get(
            minute, Decimal("100.5")
        )
        bars.append(
            {
                "start": start,
                "received_at": start + timedelta(minutes=1),
                "low": low,
                "high": max(close, Decimal("102.51")),
                "close": close,
                "volume": Decimal(1),
            }
        )
    db.fill_bars = bars


@pytest.mark.asyncio
async def test_plan_outcome_read_matches_contract(scoring_http, monkeypatch):
    client, db = scoring_http
    read = candidate_scoring.read_candidate_report

    async def read_at_fixture_time(*args, **kwargs):
        kwargs["evaluated_at"] = kwargs["evaluated_at"] or datetime(
            2026, 12, 1, 4, tzinfo=UTC
        )
        return await read(*args, **kwargs)

    monkeypatch.setattr(
        candidate_scoring, "read_candidate_report", read_at_fixture_time
    )
    _filled_candidate(db)
    response = await client.get(
        f"/mount{OUTCOMES}?market=kr&from=2026-12-01&to=2026-12-01",
        headers=TOKEN,
    )
    assert response.status_code == 200
    assert response.headers["Cache-Control"] == "no-store"
    # Four cohort statements (hk 7963) plus nine candidate reads for this fixture.
    assert len(db.statements) == 13
    assert not db.active
    body = response.json()
    validate(OUTCOMES, 200, body)
    assert body["candidate_counts"] == {"filled": 1, "no_plan": 2}
    filled, unplanned, sell = body["candidates"]
    assert (filled["outcome"], filled["reason"]) == ("filled", "full_quantity")
    assert filled["evidence"]["ref"] == "mock_strategy_orders:71"
    # 100.5 against the 100 buy limit; half of the 25 bp KR round trip.
    assert filled["fill"]["fill_vs_plan_bps"] == "50.0000"
    assert filled["fill"]["cost"] == {
        "amount": "1.2562",
        "currency": "KRW",
        "basis": "estimated",
        "model_bps": "12.5",
    }
    assert [
        (h["horizon"], h["status"], h["return_pct"], h["mae_pct"], h["reason"])
        for h in filled["horizons"]
    ] == [
        ("15m", "closed", "1.000000", "-1.000000", None),
        ("1h", "closed", "2.000000", "-2.000000", None),
        ("close", "pending", None, None, "horizon_not_closed"),
    ]
    stamps = filled["timestamps"]
    assert [
        stamps[name]
        for name in (
            "market_event_at",
            "first_received_at",
            "decided_at",
            "order_sent_at",
            "filled_at",
        )
    ] == [
        "2026-11-30T06:30:00Z",
        "2026-11-30T11:00:00Z",
        "2026-12-01T01:00:30Z",
        "2026-12-01T01:05:00Z",
        "2026-12-01T01:05:30Z",
    ]
    assert (unplanned["outcome"], unplanned["reason"]) == (
        "no_plan",
        "not_selected_for_plan",
    )
    assert (sell["outcome"], sell["reason"]) == ("no_plan", "plan_built_from_other_row")
    assert sell["not_run"]["next_condition"] == "symbol_selected_into_plan"
    example = yaml.safe_load((CONTRACT / "examples/plan_outcomes.yaml").read_text())
    validate(OUTCOMES, 200, example)
    assert body == example


@pytest.mark.asyncio
async def test_target_before_touch_matches_contract(scoring_http):
    client, db = scoring_http
    _filled_candidate(db)
    db.mock_legs = []
    db.target_first = True
    response = await client.get(
        f"/mount{OUTCOMES}?market=kr&from=2026-12-01&to=2026-12-01"
        "&evaluated_at=2026-12-01T04:00:00Z",
        headers=TOKEN,
    )
    assert response.status_code == 200
    body = response.json()
    validate(OUTCOMES, 200, body)
    example = yaml.safe_load(
        (CONTRACT / "examples/target_before_touch.yaml").read_text()
    )
    candidate = body["candidates"][0]
    assert {
        "row": body["rows"][0],
        "target_first_comparison": body["target_first_comparison"],
        "candidate_verdict": {
            key: candidate[key] for key in ("outcome", "reason", "final")
        },
    } == example
    assert body["aggregate"][0]["touch_rate"] is None


@pytest.mark.asyncio
async def test_plan_outcome_inverted_range(scoring_http):
    client, db = scoring_http
    response = await client.get(
        f"/mount{OUTCOMES}?market=kr&from=2026-12-02&to=2026-12-01",
        headers=TOKEN,
    )
    assert response.status_code == 422
    validate(OUTCOMES, 422, response.json())
    assert not db.statements


@pytest.mark.asyncio
async def test_plan_outcomes_bound_the_cohort_before_streaming(scoring_http):
    client, db = scoring_http
    db.outcome_plan_ids = list(range(301))
    response = await client.get(f"/mount{OUTCOMES}?market=kr", headers=TOKEN)
    assert response.status_code == 422
    validate(OUTCOMES, 422, response.json())
    assert "300 plans" in response.json()["detail"]
    assert len(db.statements) == 3


@pytest.mark.asyncio
async def test_plan_outcomes_page_rows_but_keep_the_cohort_aggregate(
    scoring_http, monkeypatch
):
    client, db = scoring_http
    read = candidate_scoring.read_candidate_report

    async def read_at_fixture_time(*args, **kwargs):
        kwargs["evaluated_at"] = kwargs["evaluated_at"] or datetime(
            2026, 12, 1, 4, tzinfo=UTC
        )
        return await read(*args, **kwargs)

    monkeypatch.setattr(
        candidate_scoring, "read_candidate_report", read_at_fixture_time
    )
    db.outcome_plan_ids = [812, 813]
    response = await client.get(f"/mount{OUTCOMES}?market=kr&limit=1", headers=TOKEN)
    assert response.status_code == 200
    body = response.json()
    assert len(body["rows"]) == 1
    assert body["total"] == 2 and body["next_offset"] == 1
    assert body["aggregate"][0]["counts"] == {"target_hit": 2}

    assert body["batch_id"] == 41
    validate(OUTCOMES, 200, body)

    # A newer batch lands before page two. Page two names batch 41 and the first
    # page's cutoff, so it still reads batch 41 and the same cohort.
    db.older_batches[41] = [812, 813]
    db.outcome_batch_id, db.outcome_plan_ids = 42, [900]
    pinned = f"batch_id={body['batch_id']}&evaluated_at={body['evaluated_at']}"
    page_two = await client.get(
        f"/mount{OUTCOMES}?market=kr&limit=1&offset=1&{pinned}", headers=TOKEN
    )
    assert page_two.status_code == 200, page_two.text
    assert page_two.json()["rows"][0]["plan_id"] == 813
    assert page_two.json()["next_offset"] is None
    assert page_two.json()["total"] == 2 and page_two.json()["batch_id"] == 41
    assert page_two.json()["evaluated_at"] == body["evaluated_at"]
    assert page_two.json()["aggregate"] == body["aggregate"]
    assert db.outcome_params[-1]["batch_id"] == 41
    assert db.outcome_params[-1]["latest_only"] is False

    # Without the pin the cohort moves to the newest batch.
    unpinned = await client.get(
        f"/mount{OUTCOMES}?market=kr&limit=1&offset=0", headers=TOKEN
    )
    assert unpinned.json()["batch_id"] == 42 and unpinned.json()["total"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query",
    [
        "batch_id=41",
        "evaluated_at=2026-12-01T04:00:00",
        "batch_id=41&evaluated_at=2026-12-01T04:00:00",
        "batch_id=41&evaluated_at=2999-01-01T00:00:00Z",
        "batch_id=0&evaluated_at=2026-12-01T04:00:00Z",
    ],
)
async def test_plan_outcome_continuation_pin_must_be_valid(scoring_http, query):
    client, db = scoring_http
    response = await client.get(f"/mount{OUTCOMES}?market=kr&{query}", headers=TOKEN)
    assert response.status_code == 422
    validate(OUTCOMES, 422, response.json())
    assert not db.statements


@pytest.mark.asyncio
async def test_plan_outcome_evaluated_at_alone_pins_a_date_filtered_page(scoring_http):
    client, db = scoring_http
    first = await client.get(
        f"/mount{OUTCOMES}?market=kr&from=2026-12-01&to=2026-12-01&limit=1",
        headers=TOKEN,
    )
    assert first.status_code == 200
    pin = "evaluated_at=2026-12-01T04:00:00Z"
    page = await client.get(
        f"/mount{OUTCOMES}?market=kr&from=2026-12-01&to=2026-12-01&{pin}",
        headers=TOKEN,
    )
    assert page.status_code == 200
    validate(OUTCOMES, 200, page.json())
    assert page.json()["evaluated_at"] == "2026-12-01T04:00:00Z"
    assert db.outcome_params[-1]["batch_id"] is None


@pytest.mark.asyncio
async def test_buy_rows_serve_row_kind_and_null_for_pre_hk8079_rows(scoring_http):
    client, db = scoring_http
    payload = _v4_payload()
    new_entry, legacy = payload["buy"][0], payload["buy"][1]
    # A run built by this revision stores new-entry rows with the key set.
    assert new_entry["row_kind"] == "new_entry"
    # An add_on row for the same symbol sits next to the new-entry row (hk 8079).
    add_on = {**new_entry, "row_kind": "add_on"}
    # A row stored before the key existed carries none.
    legacy = {key: value for key, value in legacy.items() if key != "row_kind"}
    payload["buy"] = [new_entry, add_on, legacy]
    db.payload = payload

    response = await client.get("/mount" + RUN, headers=TOKEN)
    assert response.status_code == 200
    body = response.json()
    validate(ROUTES[1][1], 200, body)
    # A null row_kind is absent from the JSON (the same convention as add_on_evidence).
    assert [(row["symbol"], row.get("row_kind")) for row in body["boards"]["buy"]] == [
        (new_entry["symbol"], "new_entry"),
        (add_on["symbol"], "add_on"),
        (legacy["symbol"], None),
    ]
    assert all("row_kind" not in row for row in body["boards"]["sell"])
    # hk 8467: a run stored before add_on_plan existed reads it as null.
    assert all("add_on_plan" not in row for row in payload["buy"] + payload["sell"])
    assert [row["add_on_plan"] for row in body["boards"]["buy"]] == [None] * 3


@pytest.mark.asyncio
async def test_upbit_add_on_plans_match_contract_and_example(scoring_http, monkeypatch):
    """The example is what the real builder serves for the Upbit fixture."""
    client, db = scoring_http
    _, payload = await build_upbit_run(
        monkeypatch, loss_cuts=[loss_cut("KRW-SOL", "210000")]
    )
    db.market = "upbit"
    db.payload = payload
    db.plan = None
    db.plan_symbol = "KRW-SOL"
    example = yaml.safe_load(
        (CONTRACT / "examples" / "upbit_add_on_plans.yaml").read_text()
    )

    for url, path in (
        (RUN, ROUTES[1][1]),
        (f"{RUN}/symbols/KRW-SOL", ROUTES[2][1]),
    ):
        response = await client.get("/mount" + url, headers=TOKEN)
        assert response.status_code == 200
        body = response.json()
        validate(path, 200, body)
        rows = [row for board in body["boards"].values() for row in board or []]
        served = {
            row["symbol"]: row["add_on_plan"]
            for row in rows
            if row.get("row_kind") == "add_on"
        }
        assert served == {symbol: example[symbol] for symbol in served}
        assert all(
            row["add_on_plan"] is None
            for row in rows
            if row.get("row_kind") != "add_on"
        )
        if url == RUN:
            assert set(served) == set(example)
            assert {plan["status"] for plan in served.values()} == {
                "ready",
                "held_by_weight",
                "wait_quote_check",
                "blocked_by_conflict",
            }
