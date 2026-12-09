from datetime import UTC, date, datetime, timedelta
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.core.db import get_db
from app.middleware.auth import AuthMiddleware
from app.routers import technical_rating
from app.services.technical_rating_store import record_session, session_snapshot

DAY = date(2026, 12, 9)
SETTLED = datetime(2026, 12, 9, 21, tzinfo=UTC)
PATH = "/trading/api/technical-rating?market=us&date=2026-12-09&symbol=BRK-B"
HEADER = "X-Candidate-Scoring-Read-Token"


def _row(settled):
    return {
        "symbol": "BRK.B",
        "listing": "NYSE",
        "time": datetime.combine(settled.date(), datetime.min.time(), UTC),
        "ingested_at": settled + timedelta(minutes=1),
        "input_basis_at": SETTLED + timedelta(hours=1),
        "high": 510.0,
        "low": 490.0,
        "close": 500.0,
        "volume": 100,
    }


def test_no_snapshot_for_unsettled_or_absent_target():
    row = _row(SETTLED)
    row["ingested_at"] = SETTLED - timedelta(minutes=1)
    assert session_snapshot([row], "us", DAY, {DAY: SETTLED}) is None
    assert session_snapshot([], "us", DAY, {DAY: SETTLED}) is None


def test_gap_stops_the_observation_window():
    dates = [SETTLED - timedelta(days=offset) for offset in range(12, -1, -1)]
    rows = [_row(value) for value in dates[:-5] + dates[-4:]]
    result = session_snapshot(rows, "us", DAY, {value.date(): value for value in dates})
    assert result is not None
    assert result["session_date"] == DAY
    assert result["input_basis_at"] == rows[-1]["input_basis_at"]
    assert result["rating_all"] is None
    assert result["missing_reasons"]["SMA10"] == "insufficient_history"
    assert result["missing_reasons"]["Mom"] == "insufficient_history"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enabled", "token", "expected"),
    [
        (False, "token", 404),
        (True, "", 403),
        (True, "wrong", 401),
        (True, "token", 200),
    ],
)
async def test_gated_read(monkeypatch, enabled, token, expected):
    monkeypatch.setattr(settings, "candidate_scoring_enabled", enabled)
    monkeypatch.setattr(settings, "candidate_scoring_read_token", "token")
    application = FastAPI()
    application.add_middleware(AuthMiddleware)
    application.include_router(technical_rating.router)
    db = Mock()
    db.execute = AsyncMock(return_value=Mock())
    db.execute.return_value.mappings.return_value = [
        {"session_date": DAY, "symbol": "BRK.B", "rating_all": 0.5}
    ]
    opened = Mock()

    async def session():
        opened()
        yield db

    application.dependency_overrides[get_db] = session
    async with AsyncClient(
        transport=ASGITransport(app=application), base_url="http://test"
    ) as client:
        response = await client.get(PATH, headers={HEADER: token})
    assert response.status_code == expected
    if expected == 200:
        assert response.json()["ratings"] == [
            {"session_date": "2026-12-09", "symbol": "BRK.B", "rating_all": 0.5}
        ]
        assert db.execute.call_args.args[1]["symbol"] == "BRK.B"
    else:
        opened.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("commit", [False, True])
async def test_record_session_writes_only_on_commit(monkeypatch, commit):
    target = date(2025, 12, 9)
    settled = SETTLED.replace(year=2025)
    monkeypatch.setattr(
        "app.services.technical_rating_store.session_bounds",
        lambda market, day: {target: settled},
    )
    row = _row(settled)

    async def mappings():
        yield row

    result = Mock()
    result.mappings = mappings
    result.close = AsyncMock()
    db = Mock(
        stream=AsyncMock(return_value=result), execute=AsyncMock(), commit=AsyncMock()
    )
    assert await record_session(db, "us", target, commit=commit) == 1
    result.close.assert_awaited_once()
    if commit:
        db.commit.assert_awaited_once()
        insert, records = db.execute.call_args.args
        assert "DO NOTHING" in str(insert)
        assert "GREATEST(clock_timestamp(), :input_basis_at)" in str(insert)
        assert "computed_at" not in records[0]
        assert records[0]["symbol"] == row["symbol"]
        assert records[0]["rating_all"] is None
    else:
        db.execute.assert_not_awaited()
        db.commit.assert_not_awaited()


@pytest.mark.parametrize("official_match", [False, True])
def test_kr_snapshot_requires_official_target_ohlc(official_match):
    row = _row(SETTLED)
    row.update(symbol="005930", listing="KRX", official_match=official_match)
    result = session_snapshot([row], "kr", DAY, {DAY: SETTLED})
    assert (result is not None) is official_match
