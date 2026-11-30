"""get_ohlcv canonical daily read asks fillwire first (hk 7491)."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock

import pandas as pd
import pytest

from app.mcp_server.tooling import market_data_quotes as mdq
from app.services.fillwire_chart import client as fillwire

pytestmark = pytest.mark.unit


def bar(day: int, close: str, venue: str | None = "KRX") -> fillwire.FillwireBar:
    return fillwire.FillwireBar(
        time=datetime(2026, 11, day, 0, 0, tzinfo=UTC),
        open=Decimal(close),
        high=Decimal(close),
        low=Decimal(close),
        close=Decimal(close),
        volume=Decimal("100"),
        source="FILLWIRE",
        venue=venue,
    )


def series(venue: str | None = "KRX") -> list[fillwire.FillwireBar]:
    """15 sessions, one per day, closes 70000..70014: enough for the RSI warm-up."""
    return [bar(day, str(70000 + day), venue) for day in range(1, 16)]


class _NoDbSession:
    async def __aenter__(self) -> _NoDbSession:
        raise AssertionError("DB must not be read")

    async def __aexit__(self, *exc: object) -> None:
        return None


class _FakeRepo:
    rows: dict[str, list[Any]] = {}

    def __init__(self, session: Any) -> None:
        self.session = session

    async def fetch_recent_batch(self, **_: Any) -> dict[str, list[Any]]:
        return type(self).rows


class _DbSession:
    async def __aenter__(self) -> _DbSession:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None


def enable(monkeypatch: pytest.MonkeyPatch, fetch: Any) -> None:
    monkeypatch.setattr(fillwire, "fillwire_chart_enabled", lambda cfg=None: True)
    monkeypatch.setattr(fillwire, "fetch_bars", fetch)


async def canonical(symbol: str = "005930", market_type: str = "equity_kr") -> Any:
    status: dict[str, Any] = {
        "attempted": False,
        "source": None,
        "fillwire_reason": None,
    }
    token = mdq._CHART_STATUS.set(status)
    try:
        frame = await mdq._canonical_daily_frame(symbol, market_type)
    finally:
        mdq._CHART_STATUS.reset(token)
    return frame, status


@pytest.mark.asyncio
async def test_fillwire_serves_the_canonical_window_and_names_its_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enable(monkeypatch, AsyncMock(return_value=series()))
    monkeypatch.setattr(mdq, "AsyncSessionLocal", lambda: _NoDbSession())

    frame, status = await canonical()

    assert frame is not None
    assert len(frame) == 15
    assert frame["close"].iloc[-1] == 70015.0
    assert frame.attrs["canonical_source"] == "fillwire_chart"
    assert status == {
        "attempted": True,
        "source": "fillwire_chart",
        "fillwire_reason": None,
    }
    frame_for_rsi = frame.assign(date=pd.to_datetime(frame["date"]))
    assert mdq._rsi_provenance("kis", frame_for_rsi, frame) == ("fillwire_chart", 15)


@pytest.mark.asyncio
async def test_fillwire_error_reads_the_db_exactly_as_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enable(monkeypatch, AsyncMock(side_effect=fillwire.FillwireChartError("timeout")))
    monkeypatch.setattr(mdq, "AsyncSessionLocal", lambda: _DbSession())
    monkeypatch.setattr(mdq, "DailyCandlesRepository", _FakeRepo)
    _FakeRepo.rows = {}

    frame, status = await canonical()

    assert frame is None
    assert status == {
        "attempted": True,
        "source": None,
        "fillwire_reason": "timeout",
    }


@pytest.mark.asyncio
async def test_fillwire_error_with_db_rows_keeps_the_db_provenance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    enable(
        monkeypatch, AsyncMock(side_effect=fillwire.FillwireChartError("http_error"))
    )
    monkeypatch.setattr(mdq, "AsyncSessionLocal", lambda: _DbSession())
    monkeypatch.setattr(mdq, "DailyCandlesRepository", _FakeRepo)
    _FakeRepo.rows = {"005930": ["stored-row"]}
    stored = pd.DataFrame({"date": [pd.Timestamp("2026-11-25")], "close": [71000.0]})
    monkeypatch.setattr(mdq, "rows_to_frame", lambda rows: stored)

    frame, status = await canonical()

    assert frame is stored
    assert status["source"] == "daily_candles_db"
    assert status["fillwire_reason"] == "http_error"
    assert mdq._rsi_provenance("kis", stored, frame) == (
        mdq._CANONICAL_DAILY_SOURCE,
        1,
    )


@pytest.mark.asyncio
async def test_gate_off_leaves_the_canonical_read_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fetch = AsyncMock(return_value=[bar(25, "71000")])
    monkeypatch.setattr(fillwire, "fillwire_chart_enabled", lambda cfg=None: False)
    monkeypatch.setattr(fillwire, "fetch_bars", fetch)
    monkeypatch.setattr(mdq, "AsyncSessionLocal", lambda: _DbSession())
    monkeypatch.setattr(mdq, "DailyCandlesRepository", _FakeRepo)
    _FakeRepo.rows = {}

    frame = await mdq._canonical_daily_frame("005930", "equity_kr")

    fetch.assert_not_awaited()
    assert frame is None


@pytest.mark.asyncio
async def test_get_ohlcv_reports_the_chart_source_only_when_the_gate_is_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def core(*_: Any, **__: Any) -> dict[str, Any]:
        await mdq._canonical_daily_frame("005930", "equity_kr")
        return {"symbol": "005930"}

    monkeypatch.setattr(mdq, "_get_ohlcv_core", core)
    monkeypatch.setattr(mdq, "AsyncSessionLocal", lambda: _DbSession())
    monkeypatch.setattr(mdq, "DailyCandlesRepository", _FakeRepo)
    _FakeRepo.rows = {}

    enable(monkeypatch, AsyncMock(side_effect=fillwire.FillwireChartError("timeout")))
    result = await mdq._get_ohlcv_impl("005930", include_indicators=True)
    assert result["symbol"] == "005930"
    assert result["chart_source"] == {
        "source": None,
        "fallback_reason": "timeout",
        "missing_bars": "not_collected",
    }

    monkeypatch.setattr(fillwire, "fillwire_chart_enabled", lambda cfg=None: False)
    off = await mdq._get_ohlcv_impl("005930", include_indicators=True)
    assert off == {"symbol": "005930"}
    assert mdq._CHART_STATUS.get() is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("served", "reason"),
    [
        # KRX and NXT rows for the same session: not the canonical KRX series
        (series(venue="NXT"), "partition_mismatch"),
        # the same session twice (two venues or a repeated bar)
        (series() + [bar(3, "70003")], "duplicate_session"),
        # a null close cannot warm up RSI
        ([*series()[:-1], bar(15, "0", venue="KRX")], "unusable_closes"),
        # too little history for the RSI warm-up
        (series()[:14], "insufficient_history"),
    ],
)
async def test_unusable_fillwire_series_falls_back_to_the_db(
    monkeypatch: pytest.MonkeyPatch,
    served: list[fillwire.FillwireBar],
    reason: str,
) -> None:
    if reason == "unusable_closes":
        served[-1] = fillwire.FillwireBar(
            time=served[-1].time,
            open=None,
            high=None,
            low=None,
            close=None,
            volume=None,
            source="FILLWIRE",
            venue="KRX",
        )
    enable(monkeypatch, AsyncMock(return_value=served))
    monkeypatch.setattr(mdq, "AsyncSessionLocal", lambda: _DbSession())
    monkeypatch.setattr(mdq, "DailyCandlesRepository", _FakeRepo)
    _FakeRepo.rows = {}

    frame, status = await canonical()

    assert frame is None
    assert status == {"attempted": True, "source": None, "fillwire_reason": reason}
