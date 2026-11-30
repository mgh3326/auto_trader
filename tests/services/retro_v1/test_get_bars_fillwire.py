"""retro/v1 ``get_bars`` reads fillwire first when its gate is on (hk 7491)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.services.fillwire_chart import client as fillwire
from app.services.retro_v1 import read_get_bars
from tests.services.retro_v1.support import FakeSession, bar_row, validate

pytestmark = pytest.mark.unit

DAY = date(2026, 11, 25)
OPEN_AT = datetime(2026, 11, 25, 0, 0, tzinfo=UTC)
EARLIEST = datetime(2026, 11, 24, 2, 51, tzinfo=UTC)


def research_session(rows: list[Any], earliest: datetime = EARLIEST) -> FakeSession:
    def route(sql: str) -> list[Any]:
        if "MIN(time_utc)" in sql:
            return [{"earliest": earliest}]
        return rows

    return FakeSession({"FROM research.kr_candles_1m": route})


def served_bar() -> fillwire.FillwireBar:
    return fillwire.FillwireBar(
        time=OPEN_AT,
        open=Decimal("70100"),
        high=Decimal("71000"),
        low=Decimal("69900"),
        close=Decimal("70800"),
        volume=Decimal("12345"),
        source="FILLWIRE",
        venue="KRX",
    )


@pytest.mark.asyncio
async def test_gate_off_never_asks_fillwire(monkeypatch: pytest.MonkeyPatch) -> None:
    fetch = AsyncMock(return_value=[served_bar()])
    monkeypatch.setattr(fillwire, "fillwire_chart_enabled", lambda cfg=None: False)
    monkeypatch.setattr(fillwire, "fetch_bars", fetch)

    session = FakeSession({"FROM public.kr_candles_1d": []})
    response = await read_get_bars(session, symbol="005930", tf="1d", from_=DAY, to=DAY)

    fetch.assert_not_awaited()
    validate(response, "GetBarsResponse")
    assert not any(item["field"] == "chart" for item in response["unknowns"])


@pytest.mark.asyncio
async def test_fillwire_serves_the_window_without_touching_the_db(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fetch = AsyncMock(return_value=[served_bar()])
    monkeypatch.setattr(fillwire, "fillwire_chart_enabled", lambda cfg=None: True)
    monkeypatch.setattr(fillwire, "fetch_bars", fetch)

    session = FakeSession({})
    response = await read_get_bars(session, symbol="005930", tf="1d", from_=DAY, to=DAY)

    fetch.assert_awaited_once()
    kwargs = fetch.await_args.kwargs
    assert kwargs["market"] == "kr"
    assert kwargs["symbol"] == "005930"
    assert kwargs["timeframe"] == "1d"
    assert kwargs["start"].tzinfo is not None and kwargs["end"].tzinfo is not None
    assert session.begun == 0  # no snapshot transaction: the DB was never read

    validate(response, "GetBarsResponse")
    (row,) = response["data"]
    assert (row["source"], row["venue"], row["close_price"]) == (
        "FILLWIRE",
        "KRX",
        "70800",
    )
    assert row["quantity"] == "12345"
    assert response["total"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome",
    [
        fillwire.FillwireChartError("timeout"),
        fillwire.FillwireChartError("http_error"),
        fillwire.FillwireChartError("bad_response"),
    ],
)
async def test_fillwire_failure_reads_the_db_exactly_as_before(
    monkeypatch: pytest.MonkeyPatch, outcome: fillwire.FillwireChartError
) -> None:
    monkeypatch.setattr(fillwire, "fillwire_chart_enabled", lambda cfg=None: True)
    monkeypatch.setattr(fillwire, "fetch_bars", AsyncMock(side_effect=outcome))

    stored = bar_row(
        "005930",
        OPEN_AT,
        "71000",
        venue="KRX",
        session_segment="KRX_REGULAR",
        value=None,
        retrieved_at=OPEN_AT,
        batch_id="live-20261125-0901",
        source="KIS",
    )
    response = await read_get_bars(
        research_session([stored]), symbol="005930", tf="1m", from_=DAY, to=DAY
    )

    validate(response, "GetBarsResponse")
    (row,) = response["data"]
    assert (row["source"], row["venue"], row["close_price"]) == ("KIS", "KRX", "71000")
    assert {"field": "chart", "reason": "unavailable"} in response["unknowns"]


@pytest.mark.asyncio
async def test_fillwire_failure_with_no_stored_bars_stays_missing_not_zero(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(fillwire, "fillwire_chart_enabled", lambda cfg=None: True)
    monkeypatch.setattr(
        fillwire,
        "fetch_bars",
        AsyncMock(side_effect=fillwire.FillwireChartError("timeout")),
    )

    # The collector's first bar is after the window start: the window is not
    # an empty success, the research table simply has no bars for it.
    late_start = datetime(2026, 11, 25, 1, 0, tzinfo=UTC)
    response = await read_get_bars(
        research_session([], earliest=late_start),
        symbol="005930",
        tf="1m",
        from_=DAY,
        to=DAY,
    )

    validate(response, "GetBarsResponse")
    assert response["data"] == []
    assert response["total"] == 0
    assert {"field": "chart", "reason": "unavailable"} in response["unknowns"]
    assert {"field": "data", "reason": "missing_data"} in response["unknowns"]
