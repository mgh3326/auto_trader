"""hk 6343: per-item ingest behaviour and the targets read.

Acceptance 3 (a refused row never discards the rest of the batch) and 5
(targets returns ``build_targets``' symbols and tiers unchanged) without a DB:
the session is a recording fake, the real router and writer run.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
from fakeredis import FakeAsyncRedis
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.core.db import get_db
from app.middleware.auth import AuthMiddleware
from app.routers.research_minutes_ingest import router as ingest_router
from app.services.research_candles import minute_ingest as mi
from app.services.research_candles import minute_requests
from app.services.research_candles import session_minutes_collector as sc
from app.services.research_candles.targets_cache import TargetsCache

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

_INGEST_PATH = "/trading/api/research-minutes/ingest"
_TARGETS_PATH = "/trading/api/research-minutes/targets"
_REQUESTS_PATH = "/trading/api/research-minutes/requests"
_HEADER = "X-Research-Minutes-Ingest-Token"
_TOKEN = "minutes-secret"


class _Outcome:
    def __init__(self, rowcount: int) -> None:
        self.rowcount = rowcount


class _Savepoint:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *exc: object) -> bool:
        return False


class _FakeSession:
    """Records inserts by their primary key and answers rowcount like Postgres."""

    def __init__(self, fail_symbols: set[str] | None = None) -> None:
        self.rows: list[dict[str, Any]] = []
        self.keys: set[tuple[Any, ...]] = set()
        self.commits = 0
        self.fail_symbols = fail_symbols or set()

    def begin_nested(self) -> _Savepoint:
        return _Savepoint()

    async def execute(self, statement: object, params: dict[str, Any]) -> _Outcome:
        if params["symbol"] in self.fail_symbols:
            raise RuntimeError("simulated write failure")
        key = (params["time_utc"], params["symbol"], params["venue"])
        if key in self.keys:
            return _Outcome(0)
        self.keys.add(key)
        self.rows.append(dict(params))
        return _Outcome(1)

    async def commit(self) -> None:
        self.commits += 1


def _bar(symbol: str, *, received_at: str = "2026-11-24T00:02:00Z") -> dict[str, Any]:
    return {
        "symbol": symbol,
        "venue": "KRX",
        "time_utc": "2026-11-24T00:00:00Z",
        "open": "100",
        "high": "110",
        "low": "90",
        "close": "105",
        "volume": "10",
        "received_at": received_at,
        "source": "KIS",
    }


def _build_app(db: Any) -> FastAPI:
    app = FastAPI()
    app.include_router(ingest_router)
    app.add_middleware(AuthMiddleware)
    app.dependency_overrides[get_db] = lambda: db
    return app


async def _post(body: dict[str, Any], db: Any):
    app = _build_app(db)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as client:
        return await client.post(_INGEST_PATH, json=body, headers={_HEADER: _TOKEN})


async def _get(path: str, db: Any):
    app = _build_app(db)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as client:
        return await client.get(path, headers={_HEADER: _TOKEN})


async def test_request_status_api_returns_the_registered_request_id(monkeypatch):
    redis = FakeAsyncRedis(decode_responses=True)
    key = minute_requests.RequestKey(
        market="kr", symbol="005930", venue="KRX", session="KRX_REGULAR"
    )
    submitted = await minute_requests.RequestStore(redis).submit(
        key, datetime(2026, 12, 2, 1, tzinfo=UTC), eligible=True
    )

    @asynccontextmanager
    async def redis_client():
        yield redis

    monkeypatch.setattr(minute_requests, "redis_client", redis_client)
    response = await _get(
        f"{_REQUESTS_PATH}?market=kr&symbol=005930&venue=KRX&session=KRX_REGULAR",
        _FakeSession(),
    )

    assert response.status_code == 200
    assert response.json()["request_id"] == submitted.status.request_id


@pytest.fixture(autouse=True)
def armed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        settings, "RESEARCH_MINUTES_INGEST_ENABLED", True, raising=False
    )
    monkeypatch.setattr(
        settings, "RESEARCH_MINUTES_INGEST_TOKEN", _TOKEN, raising=False
    )
    monkeypatch.setattr(
        settings, "RESEARCH_MINUTES_INGEST_TOKEN_HEADER", _HEADER, raising=False
    )


async def test_refused_items_do_not_discard_the_rest_of_the_batch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Pin the server clock so the future-received_at item is deterministic.
    real_now = datetime(2026, 11, 24, 1, 0, tzinfo=UTC)

    class _Clock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:  # noqa: N805
            return real_now if tz is None else real_now.astimezone(tz)

    monkeypatch.setattr("app.routers.research_minutes_ingest.datetime", _Clock)

    session = _FakeSession()
    body = {
        "market": "kr",
        "batch_id": "go-kis-poll-1",
        "bars": [
            _bar("005930"),
            _bar("000660"),
            {
                **_bar("035420"),
                "source": "UP-BIT",
            },  # outside the source format (hk 8874)
            _bar("051910", received_at="2026-11-24T05:00:00Z"),  # future receipt
        ],
    }

    reply = await _post(body, session)
    assert reply.status_code == 200
    payload = reply.json()
    assert payload["batch_id"] == "go-kis-poll-1"
    assert payload["received"] == 4
    assert payload["inserted"] == 2
    assert payload["already_present"] == 0
    assert payload["rejected"] == 2
    assert [r["status"] for r in payload["results"]] == [
        "inserted",
        "inserted",
        "rejected",
        "rejected",
    ]
    assert payload["results"][2]["reason"] == mi.REASON_UNKNOWN_SOURCE
    assert payload["results"][3]["reason"] == mi.REASON_RECEIVED_AT_IN_FUTURE

    # Only the two accepted rows reached the writer, with the derived fields the
    # producer does not own.
    assert [row["symbol"] for row in session.rows] == ["005930", "000660"]
    assert {row["session_segment"] for row in session.rows} == {"KRX_REGULAR"}
    assert {row["session_date"] for row in session.rows} == {
        datetime(2026, 11, 24).date()
    }
    assert {row["retrieved_at"] for row in session.rows} == {
        datetime(2026, 11, 24, 0, 2, tzinfo=UTC)
    }
    assert session.commits == 1


async def test_replay_inserts_zero_and_keeps_the_first_retrieved_at() -> None:
    session = _FakeSession()
    body = {"market": "kr", "batch_id": "go-kis-poll-1", "bars": [_bar("005930")]}

    first = (await _post(body, session)).json()
    assert first["inserted"] == 1
    assert session.rows[0]["retrieved_at"] == datetime(2026, 11, 24, 0, 2, tzinfo=UTC)

    # The same bars again, with a later claimed receipt: the row is untouched.
    replay = {
        "market": "kr",
        "batch_id": "go-kis-poll-2",
        "bars": [_bar("005930", received_at="2026-11-24T00:05:00Z")],
    }
    second = (await _post(replay, session)).json()
    assert second["inserted"] == 0
    assert second["already_present"] == 1
    assert second["results"] == [{"status": "already_present", "reason": None}]
    assert len(session.rows) == 1
    assert session.rows[0]["retrieved_at"] == datetime(2026, 11, 24, 0, 2, tzinfo=UTC)
    assert session.rows[0]["batch_id"] == "go-kis-poll-1"


async def test_a_write_failure_is_reported_per_item() -> None:
    session = _FakeSession(fail_symbols={"000660"})
    body = {"market": "kr", "bars": [_bar("005930"), _bar("000660")]}

    payload = (await _post(body, session)).json()
    assert [r["status"] for r in payload["results"]] == ["inserted", "rejected"]
    assert payload["results"][1]["reason"] == "RuntimeError"
    assert [row["symbol"] for row in session.rows] == ["005930"]


def _fake_targets() -> sc.TargetSet:
    return sc.TargetSet(
        symbols=["005930", "000660", "SPY"],
        by_origin={"kis_holdings": 1, "fixed_list": 2},
        errors=[{"origin": "manual_holdings", "error_class": "RuntimeError"}],
        truncated={"screener_snapshot": 4},
        backfill=["000660"],
        tiers=[
            sc.TierReport(
                tier="fixed", budget=50, allowance=50, candidates=3, selected=3, cut=0
            ),
            sc.TierReport(
                tier="screener_snapshot",
                budget=60,
                allowance=60,
                candidates=4,
                selected=0,
                cut=4,
            ),
        ],
        cuts=[
            {"symbol": "035420", "tier": "screener_snapshot", "reason": "budget_cut"}
        ],
    )


async def test_targets_read_returns_the_build_targets_report(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = _fake_targets()

    async def _fake_build_targets(**kwargs: Any) -> sc.TargetSet:
        assert kwargs["market"] == "kr"
        assert kwargs["user_id"] == 42
        assert kwargs["fixed_symbols_raw"] == "069500,229200"
        assert kwargs["max_symbols"] == 150
        assert kwargs["screener_top_n"] == 20
        return fake

    class _FakeKis:
        async def fetch_my_stocks(self) -> list[dict[str, Any]]:
            return []

        async def fetch_my_us_stocks(self) -> list[dict[str, Any]]:
            return []

    monkeypatch.setattr(mi, "build_targets", _fake_build_targets)
    monkeypatch.setattr("app.services.brokers.kis.client.KISClient", lambda: _FakeKis())
    monkeypatch.setattr("app.routers.research_minutes_ingest.MCP_USER_ID", 42)

    reply = await _get(f"{_TARGETS_PATH}?market=kr", object())
    assert reply.status_code == 200
    payload = reply.json()

    expected = sc.targets_report(fake)
    assert payload["market"] == "kr"
    for key, value in expected.items():
        assert payload[key] == value
    assert payload["errors"] == fake.errors
    assert isinstance(payload["generated_at"], str)


async def test_targets_read_rejects_an_unknown_market() -> None:
    reply = await _get(f"{_TARGETS_PATH}?market=jp", object())
    assert reply.status_code == 422


async def test_the_real_app_mounts_the_surface_and_gate_off_is_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end on ``app.main``: the route exists, the gate answers first."""
    monkeypatch.setattr(
        settings, "RESEARCH_MINUTES_INGEST_ENABLED", False, raising=False
    )
    from app.main import app

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as client:
        reply = await client.post(_INGEST_PATH, json={"market": "kr", "bars": []})
    assert reply.status_code == 404
    assert reply.json() == {"detail": "Not Found"}


# ------------------------------------------------------- hk 8438: tape view --


class _NoHoldingsKis:
    async def fetch_my_stocks(self) -> list[dict[str, Any]]:
        return []

    async def fetch_my_us_stocks(self) -> list[dict[str, Any]]:
        return []


@pytest.fixture
def fresh_caches(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "app.routers.research_minutes_ingest._TAPE_CACHE", TargetsCache()
    )
    monkeypatch.setattr(
        "app.routers.research_minutes_ingest._TARGETS_CACHE", TargetsCache()
    )
    monkeypatch.setattr("app.services.brokers.kis.client.KISClient", _NoHoldingsKis)
    monkeypatch.setattr("app.routers.research_minutes_ingest.MCP_USER_ID", 42)


def _tape_payload(rows: list[tuple[str, str]]) -> dict[str, Any]:
    return {
        "market": "kr",
        "view": "tape",
        "generated_at": "2026-12-04T01:00:00+00:00",
        "tape": [
            {"symbol": symbol, "origin": origin, "nxt_eligible": True}
            for symbol, origin in rows
        ],
        "tape_total": len(rows),
        "candidate_scoring_reason": None,
        "errors": [],
    }


async def test_tape_view_cuts_the_ranked_list_at_the_limit(
    monkeypatch: pytest.MonkeyPatch, fresh_caches: None
) -> None:
    rows = [("041510", "level_plans"), ("000100", "level_plans"), ("000900", "held")]

    async def _fake_tape(**kwargs: Any) -> dict[str, Any]:
        assert kwargs["market"] == "kr"
        assert kwargs["user_id"] == 42
        return _tape_payload(rows)

    monkeypatch.setattr(mi, "build_tape_payload", _fake_tape)

    reply = await _get(f"{_TARGETS_PATH}?market=kr&view=tape&limit=2", object())

    assert reply.status_code == 200
    payload = reply.json()
    assert payload["symbols"] == ["041510", "000100"]
    assert [row["origin"] for row in payload["tape"]] == ["level_plans", "level_plans"]
    assert payload["limit"] == 2
    assert payload["returned"] == 2
    assert payload["truncated"] is True
    assert payload["tape_total"] == 3
    assert payload["view"] == "tape"
    assert isinstance(payload["computed_at"], str)


async def test_tape_targets_projection_matches_fillwire_decoder(
    monkeypatch: pytest.MonkeyPatch, fresh_caches: None
) -> None:
    async def _fake_tape(**kwargs: Any) -> dict[str, Any]:
        return _tape_payload(
            [("041510", "level_plans"), ("000100", "held"), ("000900", "scoring")]
        ) | {
            "tape": [
                {"symbol": "041510", "origin": "level_plans", "nxt_eligible": True},
                {"symbol": "000100", "origin": "held", "nxt_eligible": False},
                {"symbol": "000900", "origin": "scoring", "nxt_eligible": True},
            ]
        }

    monkeypatch.setattr(mi, "build_tape_payload", _fake_tape)

    payload = (
        await _get(f"{_TARGETS_PATH}?market=kr&view=tape&limit=2", object())
    ).json()

    # Port of Fillwire's decodeEndpointTargets selection rules: `targets` wins;
    # otherwise targeted_symbols is filtered by nxt_eligible when present.
    targets = payload.get("targets")
    if targets is None:
        targets = payload.get("targeted_symbols")
        nxt = set(payload.get("nxt_eligible", []))
        if nxt:
            targets = [symbol for symbol in targets if symbol in nxt]
    assert payload["market"] == "kr"
    assert payload["targeted_symbols"] == ["041510", "000100"]
    assert payload["nxt_eligible"] == ["041510"]
    assert targets == ["041510"]


async def test_tape_view_defaults_to_limit_40_and_says_when_nothing_is_cut(
    monkeypatch: pytest.MonkeyPatch, fresh_caches: None
) -> None:
    async def _fake_tape(**kwargs: Any) -> dict[str, Any]:
        return _tape_payload([("000100", "level_plans")])

    monkeypatch.setattr(mi, "build_tape_payload", _fake_tape)

    payload = (await _get(f"{_TARGETS_PATH}?market=kr&view=tape", object())).json()

    assert payload["limit"] == 40
    assert payload["symbols"] == ["000100"]
    assert payload["truncated"] is False


async def test_a_041510_reduce_plan_reaches_the_tape_within_40_with_38_holdings(
    monkeypatch: pytest.MonkeyPatch, fresh_caches: None
) -> None:
    """The real tape payload and slicing, with the origins that decide the order."""
    from app.services.research_candles import session_minutes_collector as collector

    holdings = [f"{n:06d}" for n in range(1000, 1038)]
    fixed = ["069500", "229200"]
    level_plans = collector.level_plan_priority(
        [
            {"symbol": "000100", "side": "buy", "scoring_rank": 1, "state": "active"},
            {
                "symbol": "041510",
                "side": "reduce",
                "scoring_rank": None,
                "state": "active",
            },
        ],
        "kr",
    )
    entries = collector.tape_priority(
        "kr",
        level_plans=level_plans,
        held=holdings,
        fixed=fixed,
        scoring=[],
    )

    async def _tape_targets(**kwargs: Any) -> collector.TapeSet:
        return collector.TapeSet(
            entries=entries,
            nxt_eligible={symbol for symbol, _ in entries},
            errors=[],
            scoring_reason=None,
        )

    monkeypatch.setattr(mi, "tape_targets", _tape_targets)

    payload = (
        await _get(f"{_TARGETS_PATH}?market=kr&view=tape&limit=40", object())
    ).json()

    assert payload["symbols"][0] == "041510"
    assert "041510" in payload["symbols"]
    assert payload["returned"] == 40
    assert payload["truncated"] is True  # 2 plans + 38 held + 2 fixed = 42 candidates


async def test_limit_outside_the_range_is_rejected(fresh_caches: None) -> None:
    low = await _get(f"{_TARGETS_PATH}?market=kr&view=tape&limit=0", object())
    high = await _get(f"{_TARGETS_PATH}?market=kr&view=tape&limit=151", object())
    assert low.status_code == 422
    assert high.status_code == 422


async def test_the_default_view_carries_no_tape_fields(
    monkeypatch: pytest.MonkeyPatch, fresh_caches: None
) -> None:
    fake = _fake_targets()

    async def _fake_build_targets(**kwargs: Any) -> sc.TargetSet:
        return fake

    monkeypatch.setattr(mi, "build_targets", _fake_build_targets)

    payload = (await _get(f"{_TARGETS_PATH}?market=kr&limit=3", object())).json()

    assert payload["targeted_symbols"] == fake.symbols
    for key in ("tape", "symbols", "truncated", "returned", "view"):
        assert key not in payload
