"""SELECT-only reader shapes with a fake session (hk 7857); DB round trip is CI's."""

from __future__ import annotations

import datetime as dt
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.services.toss_ai_signals import reader

pytestmark = pytest.mark.unit

NOW = dt.datetime(2030, 3, 4, 9, 8, 30, tzinfo=dt.UTC)


class _Scalars:
    def __init__(self, rows) -> None:
        self._rows = list(rows)

    def all(self):
        return list(self._rows)

    def first(self):
        return self._rows[0] if self._rows else None


class _Result:
    def __init__(self, rows) -> None:
        self._rows = list(rows)

    def scalars(self):
        return _Scalars(self._rows)


class _Session:
    def __init__(self, results) -> None:
        self.results = list(results)
        self.statements: list[str] = []

    async def execute(self, statement, params=None):
        self.statements.append(str(statement))
        return self.results.pop(0)


def _row(**overrides):
    values = {
        "trace_id": "trace-1",
        "signal_id": "sig-1",
        "symbol": "005930",
        "product_code": "A005930",
        "asset_type": "STOCK",
        "signal_direction": "BUY",
        "category_type": "급등주",
        "investment_type": "단기",
        "base_date": dt.date(2030, 3, 4),
        "observed_at": NOW - dt.timedelta(hours=1),
        "observed_at_raw": "2030-03-04T08:08:30+00:00",
        "first_received_at": NOW,
        "ingested_at": NOW,
        "profit_loss_rate": Decimal("0.025"),
        "reasoning_description": "반도체 업황 개선",
        "keywords": ["반도체"],
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _news_row(trace_id="trace-1", news_id="n1"):
    return SimpleNamespace(
        trace_id=trace_id,
        news_id=news_id,
        news_source="news",
        agency_name="연합",
        title="삼성전자 HBM 수주",
        provider_created_at=NOW - dt.timedelta(hours=2),
    )


def test_direction_sign_mapping() -> None:
    assert reader.direction_sign("BUY") == 1
    assert reader.direction_sign("매도") == -1
    assert reader.direction_sign("HOLD") is None
    assert reader.direction_sign(None) is None


def test_direction_sign_maps_integer_and_numeric_text() -> None:
    assert reader.direction_sign(1) == 1
    assert reader.direction_sign(-1) == -1
    assert reader.direction_sign("1") == 1
    assert reader.direction_sign("-1") == -1
    assert reader.direction_sign(0) is None
    assert reader.direction_sign("0") is None
    assert reader.direction_sign(2) is None
    assert reader.direction_sign(True) is None
    assert reader.direction_sign("x") is None


@pytest.mark.asyncio
async def test_read_signals_shapes_rows_with_news() -> None:
    session = _Session([_Result([_row()]), _Result([_news_row()])])
    rows = await reader.read_signals(session, symbol="005930", limit=5)
    assert len(rows) == 1
    row = rows[0]
    assert row["symbol"] == "005930"
    assert row["direction_sign"] == 1
    assert row["profit_loss_rate"] == "0.025"
    assert row["news"] == [
        {
            "id": "n1",
            "source": "news",
            "agency": "연합",
            "title": "삼성전자 HBM 수주",
            "created_at": (NOW - dt.timedelta(hours=2)).isoformat(),
        }
    ]
    assert "ORDER BY" in session.statements[0]
    assert "trace_id DESC" in session.statements[0]
    assert row["base_date"] == "2030-03-04"
    assert row["observed_at"] == (NOW - dt.timedelta(hours=1)).isoformat()
    assert row["ingested_at"] == NOW.isoformat()


@pytest.mark.asyncio
async def test_read_signals_empty_without_rows() -> None:
    session = _Session([_Result([])])
    assert await reader.read_signals(session) == []
    assert len(session.statements) == 1


@pytest.mark.asyncio
async def test_latest_before_cutoff_maps_sign() -> None:
    session = _Session([_Result([_row()])])
    out = await reader.read_latest_signal_before(session, "005930", NOW)
    assert out.direction == 1
    assert out.reason == "signal_before_cutoff"
    assert out.trace_id == "trace-1"
    statement = session.statements[0]
    # The commit time is part of the point-in-time proof: a cutoff evaluated
    # before the loader committed the row must not see it.
    assert "ingested_at" in statement
    assert "observed_at" in statement


@pytest.mark.asyncio
async def test_latest_before_cutoff_missing_without_rows() -> None:
    session = _Session([_Result([])])
    out = await reader.read_latest_signal_before(session, "005930", NOW)
    assert out.direction is None
    assert out.reason == "no_signal_before_cutoff"


@pytest.mark.asyncio
async def test_latest_before_cutoff_missing_on_unknown_direction() -> None:
    session = _Session([_Result([_row(signal_direction="HOLD")])])
    out = await reader.read_latest_signal_before(session, "005930", NOW)
    assert out.direction is None
    assert out.reason == "direction_unknown"
