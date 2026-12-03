"""KR swing read endpoint: shared candidate-scoring gate and the fold (hk 8231)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.core.db import get_db
from app.middleware.auth import AuthMiddleware
from app.routers import kr_swing
from app.services.kr_swing.reader import group_rows

PATH = "/trading/api/kr-swing/signals?date=2026-04-14"
TOKEN = {"X-Candidate-Scoring-Read-Token": "synthetic-token"}
SESSION = date(2026, 4, 14)


def _row(signal_id, grp="A", kind=None, horizon=None, touch=None):
    return SimpleNamespace(
        id=signal_id,
        rule_version="kr-swing-200d-v1",
        session_date=SESSION,
        symbol="000001",
        grp=grp,
        display_only=False,
        close=Decimal("100"),
        conditions={"breakout": True},
        capture_time=datetime(2026, 4, 15, 8, 30, tzinfo=UTC),
        capture_source="krx_official_daily",
        first_enterable_at=datetime(2026, 4, 15, 0, 0, tzinfo=UTC),
        universe_basis="kr_symbol_universe:current_row_at_record",
        kind=kind,
        horizon=horizon,
        fill_status="filled" if kind else None,
        entry_session=None,
        entry_price=Decimal("101") if kind else None,
        exit_session=None,
        net_return=Decimal("0.01") if kind else None,
        mfe=None,
        mae=None,
        touch_result=touch,
        touch_session=None,
    )


def test_signal_with_only_a_horizon_row_is_observing() -> None:
    (record,) = group_rows([_row(1, kind="horizon", horizon=1)])
    assert record["status"] == "observing"
    assert record["outcomes"][0]["net_return"] == "0.01"


def test_signal_with_first_touch_is_completed_and_keeps_every_group() -> None:
    records = group_rows(
        [
            _row(1, kind="horizon", horizon=1),
            _row(1, kind="first_touch", horizon=20, touch="target"),
            _row(2, grp="B"),
        ]
    )
    by_id = {record["signal_id"]: record for record in records}
    assert by_id[1]["status"] == "completed"
    assert by_id[2]["status"] == "observing"
    assert by_id[2]["outcomes"] == []
    assert by_id[2]["group"] == "B"


class _Rows:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _FakeDB:
    def __init__(self) -> None:
        self.entered = 0

    async def execute(self, statement, params=None):
        return _Rows([_row(1, kind="horizon", horizon=1)])


@pytest.fixture
def swing_http(monkeypatch):
    monkeypatch.setattr(settings, "candidate_scoring_enabled", True)
    monkeypatch.setattr(settings, "candidate_scoring_read_token", "synthetic-token")
    db = _FakeDB()
    app = FastAPI()
    app.add_middleware(AuthMiddleware)
    app.include_router(kr_swing.router)

    async def session():
        db.entered += 1
        yield db

    app.dependency_overrides[get_db] = session
    return app, db


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "enabled,configured,headers,status",
    [
        (False, "synthetic-token", TOKEN, 404),
        (True, "", TOKEN, 403),
        (True, "synthetic-token", {}, 403),
        (True, "synthetic-token", {"X-Candidate-Scoring-Read-Token": "wrong"}, 401),
    ],
)
async def test_gate_and_token_run_before_the_database(
    swing_http, monkeypatch, enabled, configured, headers, status
):
    app, db = swing_http
    monkeypatch.setattr(settings, "candidate_scoring_enabled", enabled)
    monkeypatch.setattr(settings, "candidate_scoring_read_token", configured)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(PATH, headers=headers)
    assert response.status_code == status
    assert db.entered == 0


@pytest.mark.asyncio
async def test_authorised_read_returns_the_session_signals(swing_http):
    app, db = swing_http
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(PATH, headers=TOKEN)
    assert response.status_code == 200
    body = response.json()
    assert body["schema_version"] == "kr-swing-signals/v1"
    assert body["session_date"] == "2026-04-14"
    assert body["signals"][0]["status"] == "observing"
    assert db.entered == 1
