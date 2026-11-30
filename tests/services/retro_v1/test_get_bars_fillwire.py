"""retro/v1 ``get_bars`` reads fillwire first when its gate is on (hk 7491)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock

import pytest

from app.services.fillwire_chart import client as fillwire
from app.services.retro_v1 import read_get_bars
from app.services.retro_v1.envelope import RetroReadError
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


def served_bar(
    time: datetime = OPEN_AT, close: str = "70800", venue: str | None = "KRX"
) -> fillwire.FillwireBar:
    return fillwire.FillwireBar(
        time=time,
        open=Decimal("70100"),
        high=Decimal("71000"),
        low=Decimal("69900"),
        close=Decimal(close),
        volume=Decimal("12345"),
        source="FILLWIRE",
        venue=venue,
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

    stored = bar_row("005930", OPEN_AT, "71000", venue="KRX", source="KIS")
    session = FakeSession({"FROM public.kr_candles_1d": [stored]})
    response = await read_get_bars(session, symbol="005930", tf="1d", from_=DAY, to=DAY)

    validate(response, "GetBarsResponse")
    (row,) = response["data"]
    assert (row["source"], row["venue"], row["close_price"]) == ("KIS", "KRX", "71000")
    assert {"field": "chart", "reason": "unavailable"} in response["unknowns"]


@pytest.mark.asyncio
async def test_kr_minute_bars_stay_on_the_research_tables_with_fillwire_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fetch = AsyncMock(return_value=[served_bar()])
    monkeypatch.setattr(fillwire, "fillwire_chart_enabled", lambda cfg=None: True)
    monkeypatch.setattr(fillwire, "fetch_bars", fetch)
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

    fetch.assert_not_awaited()
    (row,) = response["data"]
    assert row["session_segment"] == "KRX_REGULAR"
    assert row["source"] == "KIS"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bars",
    [
        # outside the requested [lo, hi) window (KST day 2026-11-25)
        [served_bar(time=datetime(2026, 11, 26, 0, 0, tzinfo=UTC))],
        # duplicate (time, venue) key
        [served_bar(), served_bar()],
    ],
)
async def test_served_window_out_of_bounds_or_duplicated_falls_back(
    monkeypatch: pytest.MonkeyPatch, bars: list[fillwire.FillwireBar]
) -> None:
    monkeypatch.setattr(fillwire, "fillwire_chart_enabled", lambda cfg=None: True)
    monkeypatch.setattr(fillwire, "fetch_bars", AsyncMock(return_value=bars))
    session = FakeSession({"FROM public.kr_candles_1d": []})

    response = await read_get_bars(session, symbol="005930", tf="1d", from_=DAY, to=DAY)

    validate(response, "GetBarsResponse")
    assert response["data"] == []
    assert {"field": "chart", "reason": "unavailable"} in response["unknowns"]
    assert session.begun == 1  # the DB was read


@pytest.mark.asyncio
async def test_served_bars_come_back_in_stored_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    later = served_bar(time=datetime(2026, 11, 25, 6, 0, tzinfo=UTC), close="72000")
    earlier = served_bar(time=datetime(2026, 11, 25, 0, 0, tzinfo=UTC), close="71000")
    monkeypatch.setattr(fillwire, "fillwire_chart_enabled", lambda cfg=None: True)
    monkeypatch.setattr(
        fillwire, "fetch_bars", AsyncMock(return_value=[later, earlier])
    )

    response = await read_get_bars(
        FakeSession({}), symbol="005930", tf="1d", from_=DAY, to=DAY
    )

    assert [row["close_price"] for row in response["data"]] == ["71000", "72000"]


@pytest.mark.asyncio
async def test_cursor_from_a_fillwire_page_fails_on_a_db_continuation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(fillwire, "fillwire_chart_enabled", lambda cfg=None: True)
    two = [
        served_bar(time=datetime(2026, 11, 25, 0, 0, tzinfo=UTC)),
        served_bar(time=datetime(2026, 11, 25, 6, 0, tzinfo=UTC), close="72000"),
    ]
    monkeypatch.setattr(fillwire, "fetch_bars", AsyncMock(return_value=two))
    first = await read_get_bars(
        FakeSession({}), symbol="005930", tf="1d", from_=DAY, to=DAY, limit=1
    )
    cursor = first["next_cursor"]
    assert cursor, "the first page must issue a continuation cursor"

    # Fillwire times out on the continuation: the DB would serve the page, and
    # the cursor from the fillwire page must not re-slice that population.
    monkeypatch.setattr(
        fillwire,
        "fetch_bars",
        AsyncMock(side_effect=fillwire.FillwireChartError("timeout")),
    )
    with pytest.raises(RetroReadError):
        await read_get_bars(
            FakeSession({"FROM public.kr_candles_1d": []}),
            symbol="005930",
            tf="1d",
            from_=DAY,
            to=DAY,
            limit=1,
            cursor=cursor,
        )


@pytest.mark.asyncio
async def test_kr_minute_with_no_stored_bars_stays_missing_not_zero(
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
    assert {"field": "data", "reason": "missing_data"} in response["unknowns"]
    assert not any(item["field"] == "chart" for item in response["unknowns"])
