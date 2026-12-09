"""KR signals read endpoint: shared candidate-scoring gate and the read shape (hk 8600)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.core.db import get_db
from app.middleware.auth import AuthMiddleware
from app.routers import kr_signals
from app.services.kr_signals import reader

pytestmark = pytest.mark.unit

PATH = "/trading/api/kr-signals?date=2026-12-07"
TOKEN = {"X-Candidate-Scoring-Read-Token": "synthetic-token"}
COMPUTED = datetime(2026, 12, 8, 7, 30, 5, tzinfo=UTC)
BASIS = datetime(2026, 12, 7, 22, 10, tzinfo=UTC)
RECEIPT = datetime(2026, 12, 7, 22, 12, tzinfo=UTC)


def _run_row(**overrides):
    base = {
        "id": 11,
        "session_date": date(2026, 12, 7),
        "computed_at": COMPUTED,
        "input_basis_at": BASIS,
        "last_good_receipt_at": RECEIPT,
        "definition_versions": {"high52": "v1", "vol": "v1", "rs": "v1"},
        "backfilled": False,
        "universe_basis": "kr_symbol_universe:current_row_at_record",
        "counts": {"universe": 2728},
        "run_count": 2,
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def _event_row(symbol, signal, stage):
    return SimpleNamespace(
        symbol=symbol,
        name=f"name-{symbol}",
        exchange="KOSDAQ",
        signal=signal,
        stage=stage,
        definition_version="v1",
        signal_values={"pct": "-0.01"},
        first_captured_at=COMPUTED,
        run_id=11,
        backfilled=False,
    )


class _Rows:
    def __init__(self, rows=None, scalar=None):
        self._rows = rows or []
        self._scalar = scalar

    def all(self):
        return self._rows

    def first(self):
        return self._rows[0] if self._rows else None

    def one(self):
        return self._rows[0]

    def scalar_one(self):
        return self._scalar


class _FakeDB:
    """Dispatches on the SQL text; counts how often the database is touched."""

    def __init__(self, *, run=True, scoring=True) -> None:
        self.entered = 0
        self.run = run
        self.scoring = scoring
        self.statements: list[str] = []
        self.concurrent_rerun = False
        self.pinned = False
        self.old_version = False

    async def execute(self, statement, params=None):
        sql = str(statement)
        self.statements.append(sql)
        if sql == "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY":
            self.pinned = len(self.statements) == 1
            return _Rows()
        if "FROM research.kr_signal_provisional" in sql:
            return _Rows(
                [
                    SimpleNamespace(
                        total=1,
                        minute=RECEIPT,
                        signals=[
                            {
                                "symbol": "000100",
                                "basis": "provisional",
                                "status": "not_evaluable",
                                "reason": "missing_session_bar",
                            }
                        ],
                    )
                ]
            )
        if "FROM research.kr_signal_runs" in sql:
            if not self.run:
                return _Rows()
            if self.old_version:
                if (
                    params.get("version") == "v1"
                    and params.get("signal") == "high52"
                    and "jsonb_each_text(definition_versions)" in sql
                ):
                    count_before_version = (
                        sql.index("count(*) OVER ()")
                        < sql.index("jsonb_each_text(definition_versions)")
                        and "WITH session_runs AS" in sql
                    )
                    return _Rows([_run_row(run_count=2 if count_before_version else 1)])
                return _Rows(
                    [
                        _run_row(
                            id=12,
                            computed_at=COMPUTED + timedelta(hours=1),
                            input_basis_at=BASIS + timedelta(hours=1),
                            last_good_receipt_at=RECEIPT + timedelta(hours=1),
                            definition_versions={
                                "high52": "v2",
                                "vol": "v1",
                                "rs": "v1",
                            },
                        )
                    ]
                )
            return _Rows([_run_row()])
        if "GROUP BY e.signal, e.stage" in sql:
            return _Rows(
                [
                    SimpleNamespace(signal="high52", stage="near", n=2),
                    SimpleNamespace(signal="vol", stage="surge", n=1),
                ]
            )
        if "SELECT count(*) FROM research.kr_signal_events" in sql:
            return _Rows(scalar=4 if self.concurrent_rerun and not self.pinned else 3)
        if "FROM research.kr_signal_events e" in sql:
            return _Rows(
                [
                    _event_row("000100", "high52", "near"),
                    _event_row("000200", "high52", "near"),
                    _event_row("000300", "vol", "surge"),
                    *(
                        [_event_row("000400", "vol", "surge")]
                        if self.concurrent_rerun and not self.pinned
                        else []
                    ),
                ]
            )
        if "candidate_scoring_runs" in sql:
            if not self.scoring:
                return _Rows([])
            head = {
                "run_id": "scoring-run-1",
                "cutoff_at": COMPUTED,
                "stored_at": COMPUTED,
            }
            return _Rows(
                [
                    SimpleNamespace(**head, board="buy", symbol="000100", rank="3"),
                    SimpleNamespace(**head, board="sell", symbol="000200", rank=None),
                    SimpleNamespace(**head, board=None, symbol=None, rank=None),
                ]
            )
        raise AssertionError(sql)


@pytest.fixture
def signals_http(monkeypatch):
    monkeypatch.setattr(settings, "candidate_scoring_enabled", True)
    monkeypatch.setattr(settings, "candidate_scoring_read_token", "synthetic-token")
    db = _FakeDB()
    app = FastAPI()
    app.add_middleware(AuthMiddleware)
    app.include_router(kr_signals.router)

    async def session():
        db.entered += 1
        yield db

    app.dependency_overrides[get_db] = session
    return app, db


def _client(app):
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enabled", "configured", "headers", "status"),
    [
        (False, "synthetic-token", TOKEN, 404),
        (True, "", TOKEN, 403),
        (True, "synthetic-token", {}, 403),
        (True, "synthetic-token", {"X-Candidate-Scoring-Read-Token": "wrong"}, 401),
    ],
)
async def test_gate_and_token_run_before_the_database(
    signals_http, monkeypatch, enabled, configured, headers, status
):
    app, db = signals_http
    monkeypatch.setattr(settings, "candidate_scoring_enabled", enabled)
    monkeypatch.setattr(settings, "candidate_scoring_read_token", configured)
    async with _client(app) as client:
        response = await client.get(PATH, headers=headers)
    assert response.status_code == status
    assert db.entered == 0
    assert db.statements == []


@pytest.mark.asyncio
async def test_only_get_is_allowed_and_a_post_never_reaches_the_database(signals_http):
    app, db = signals_http
    async with _client(app) as client:
        response = await client.post(PATH, headers=TOKEN)
    assert response.status_code == 404
    assert db.entered == 0


@pytest.mark.asyncio
async def test_the_response_carries_counts_run_times_and_candidate_presence(
    signals_http,
):
    app, db = signals_http
    async with _client(app) as client:
        response = await client.get(PATH, headers=TOKEN)
    assert response.status_code == 200
    body = response.json()
    assert body["schema_version"] == "kr-signals/v1"
    assert body["session_date"] == "2026-12-07"
    run = body["run"]
    assert run["computed_at"] == "2026-12-08T07:30:05+00:00"
    assert run["input_basis_at"] == "2026-12-07T22:10:00+00:00"
    assert run["last_good_receipt_at"] == "2026-12-07T22:12:00+00:00"
    assert run["definition_versions"] == {"high52": "v1", "vol": "v1", "rs": "v1"}
    assert run["backfilled"] is False
    assert run["run_count"] == 2
    # Every known stage is present in the counts, zero when none.
    assert body["counts"]["high52"] == {"near": 2, "breakout": 0}
    assert body["counts"]["vol"] == {"surge": 1, "breakout": 0}
    assert body["counts"]["rs"] == {"leader": 0}
    assert body["total"] == 3
    by_symbol = {row["symbol"]: row for row in body["signals"]}
    assert by_symbol["000100"]["candidate"] == {
        "in_latest_run": True,
        "board": "buy",
        "rank": 3,
    }
    # On the board without a rank: present, rank null.
    assert by_symbol["000200"]["candidate"] == {
        "in_latest_run": True,
        "board": "sell",
        "rank": None,
    }
    # Not in the latest scoring run: absent, never inferred.
    assert by_symbol["000300"]["candidate"] == {
        "in_latest_run": False,
        "board": None,
        "rank": None,
    }
    row = by_symbol["000100"]
    assert row["first_captured_at"] == "2026-12-08T07:30:05+00:00"
    assert row["values"] == {"pct": "-0.01"}
    assert row["definition_version"] == "v1"
    assert body["candidate_scoring_run"]["run_id"] == "scoring-run-1"


@pytest.mark.asyncio
async def test_a_rerun_between_count_and_page_stays_outside_the_request_snapshot(
    signals_http,
):
    app, db = signals_http
    db.concurrent_rerun = True
    async with _client(app) as client:
        response = await client.get(PATH, headers=TOKEN)
    assert response.status_code == 200
    body = response.json()
    assert body["counts"]["vol"]["surge"] == 1
    assert body["total"] == 3
    assert len(body["signals"]) == 3


@pytest.mark.asyncio
async def test_an_explicit_older_version_selects_matching_run_times(signals_http):
    app, db = signals_http
    db.old_version = True
    async with _client(app) as client:
        response = await client.get(f"{PATH}&signal=high52&version=v1", headers=TOKEN)
    assert response.status_code == 200
    run = response.json()["run"]
    assert run["run_id"] == 11
    assert run["definition_versions"]["high52"] == "v1"
    assert run["computed_at"] == COMPUTED.isoformat()
    assert run["input_basis_at"] == BASIS.isoformat()
    assert run["last_good_receipt_at"] == RECEIPT.isoformat()


@pytest.mark.asyncio
async def test_version_filter_preserves_the_date_wide_run_count(signals_http):
    app, db = signals_http
    db.old_version = True
    async with _client(app) as client:
        latest = await client.get(PATH, headers=TOKEN)
        earlier = await client.get(f"{PATH}&signal=high52&version=v1", headers=TOKEN)
    assert latest.status_code == earlier.status_code == 200
    assert latest.json()["run"]["run_id"] != earlier.json()["run"]["run_id"]
    assert latest.json()["run"]["run_count"] == earlier.json()["run"]["run_count"] == 2


@pytest.mark.asyncio
async def test_a_date_without_a_run_is_an_empty_answer_not_an_error(signals_http):
    app, db = signals_http
    db.run = False
    async with _client(app) as client:
        response = await client.get(PATH, headers=TOKEN)
    assert response.status_code == 200
    assert response.json()["run"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query",
    [
        "date=not-a-date",
        "date=2026-12-07&signal=macd",
        "date=2026-12-07&stage=sideways",
        "date=2026-12-07&limit=0",
        "date=2026-12-07&limit=501",
        "date=2026-12-07&offset=-1",
        "date=2026-12-07&version=latest",
        "",
    ],
)
async def test_bad_query_parameters_are_refused_before_the_database(
    signals_http, query
):
    app, db = signals_http
    async with _client(app) as client:
        response = await client.get(f"/trading/api/kr-signals?{query}", headers=TOKEN)
    assert response.status_code == 422
    assert db.statements == []


def test_the_effective_version_follows_the_date_run_unless_one_is_asked_for() -> None:
    condition, params = reader.version_clause(
        {"high52": "v2", "vol": "v1", "rs": "v1"}, None
    )
    assert condition.count("e.signal =") == 3
    assert "v2" in params.values() and "v1" in params.values()
    explicit, explicit_params = reader.version_clause({"high52": "v2"}, "v1")
    assert explicit == "e.definition_version = :version"
    assert explicit_params == {"version": "v1"}
    assert reader.version_clause({}, None)[0] == "FALSE"


def test_candidate_presence_prefers_the_buy_board_and_tolerates_unranked_rows() -> None:
    rows = [
        SimpleNamespace(symbol="000100", board="sell", rank="9"),
        SimpleNamespace(symbol="000100", board="buy", rank="2"),
        SimpleNamespace(symbol="000200", board="sell", rank="x"),
    ]
    present = reader.candidate_presence(rows, ["000100", "000200", "000300"])
    assert present["000100"] == {"in_latest_run": True, "board": "buy", "rank": 2}
    assert present["000200"] == {"in_latest_run": True, "board": "sell", "rank": None}
    assert present["000300"]["in_latest_run"] is False


@pytest.mark.asyncio
async def test_provisional_view_shares_gate_and_keeps_confirmed_default(signals_http):
    app, _ = signals_http
    async with _client(app) as client:
        pending = await client.get(f"{PATH}&basis=provisional", headers=TOKEN)
        confirmed = await client.get(PATH, headers=TOKEN)
    assert pending.status_code == confirmed.status_code == 200
    assert pending.json()["signals"][0]["basis"] == "provisional"
    assert pending.json()["signals"][0]["status"] == "not_evaluable"
    assert confirmed.json()["run"]["run_id"] == 11
    assert all(row["basis"] == "confirmed" for row in confirmed.json()["signals"])
