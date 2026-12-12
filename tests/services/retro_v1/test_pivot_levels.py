"""``pivot_levels`` reader (hk 8830): stored bars in, confirmed pivots out."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from app.services.retro_v1 import pivot_levels, read_pivot_levels
from app.services.retro_v1.envelope import RetroReadError
from tests.services.retro_v1.support import FakeSession, bar_row, validate
from tests.services.retro_v1.test_get_bars_minutes import EARLIEST, minute

pytestmark = pytest.mark.unit

HOUR = timedelta(hours=1)
KST_OFFSET = timedelta(hours=9)


def freeze(monkeypatch: pytest.MonkeyPatch, now: datetime) -> None:
    class Frozen(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
            return now

    monkeypatch.setattr(pivot_levels, "datetime", Frozen)


def kst(day: int, hour: int, *, month: int = 12) -> datetime:
    """A KST wall time of 2026 as UTC."""
    return datetime(2026, month, day, hour, tzinfo=UTC) - KST_OFFSET


# --------------------------------------------------------------------------
# UPBIT KRW-BTC 1h: the three highs the operator marked (hk 8830 evidence)
# --------------------------------------------------------------------------
BASE = Decimal("60000000")
GOLDEN = {  # bar start (KST) -> exact high
    kst(10, 22): Decimal("65873000"),
    kst(11, 5): Decimal("64743000"),
    kst(12, 18): Decimal("64642000"),
}


def btc_hour(start: datetime, high: Decimal | None = None) -> dict[str, Any]:
    """One stored minute per hour; the coverage range proves the rest empty."""
    top = high if high is not None else BASE
    return bar_row(
        "KRW-BTC",
        start,
        str(BASE),
        venue="upbit",
        source="upbit_rest",
        source_event_at=start + timedelta(minutes=1),
        high=top,
        low=BASE,
    )


def btc_session(highs: dict[datetime, Decimal], last_hour: datetime) -> FakeSession:
    first = kst(10, 0) - 3 * HOUR
    rows = []
    cursor = first
    while cursor <= last_hour:
        rows.append(btc_hour(cursor, highs.get(cursor)))
        cursor += HOUR
    coverage = [{"covered_from": first - HOUR, "covered_until": last_hour + 2 * HOUR}]
    return FakeSession(
        {
            "FROM public.crypto_candles_1m": rows,
            "FROM public.upbit_minute_collection_coverage": coverage,
        }
    )


async def read_btc(session: FakeSession, **kw: Any) -> dict[str, Any]:
    response = await read_pivot_levels(
        session,
        symbol="KRW-BTC",
        market="crypto",
        tf="1h",
        from_=date(2026, 12, 10),
        to=date(2026, 12, 12),
        **kw,
    )
    validate(response, "PivotLevelsResponse")
    return response


@pytest.mark.asyncio
async def test_golden_btc_1h_pivot_highs_with_their_confirmation_times(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    last = kst(12, 20)  # the 20:00 KST bar, closing 21:00 KST
    freeze(monkeypatch, last + 2 * HOUR)
    response = await read_btc(btc_session(GOLDEN, last))
    rows = response["data"]
    assert [
        (r["kind"], r["bar_time"], r["price"], r["confirmed_at"]) for r in rows
    ] == [
        ("high", "2026-12-10T13:00:00Z", "65873000", "2026-12-10T16:00:00Z"),
        ("high", "2026-12-10T20:00:00Z", "64743000", "2026-12-10T23:00:00Z"),
        ("high", "2026-12-12T09:00:00Z", "64642000", "2026-12-12T12:00:00Z"),
    ]
    # 12/12 18:00 KST is confirmed once the 20:00 KST bar has closed (21:00 KST)
    assert rows[2]["confirmed_at"] == "2026-12-12T12:00:00Z"
    assert all(
        r["market"] == "crypto" and r["tf"] == "1h" and r["currency"] == "KRW"
        for r in rows
    )
    assert all(r["venue"] == "upbit" and r["provisional"] is False for r in rows)
    assert all("session_segment" not in r for r in rows)
    assert response["total"] == 3 and response["unknowns"] == []


@pytest.mark.asyncio
async def test_a_pivot_is_not_known_before_its_second_right_bar_closes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    last = kst(12, 19)  # the 20:00 KST bar is not stored yet
    freeze(monkeypatch, last + HOUR)
    response = await read_btc(btc_session(GOLDEN, last))
    assert [r["bar_time"] for r in response["data"]] == [
        "2026-12-10T13:00:00Z",
        "2026-12-10T20:00:00Z",
    ]


@pytest.mark.asyncio
async def test_provisional_candidates_follow_the_confirmed_rows_only_on_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    last = kst(12, 20)
    freeze(monkeypatch, last + 2 * HOUR)
    highs = {**GOLDEN, last: BASE + 1}  # the newest bar is the higher of the last two
    plain = await read_btc(btc_session(highs, last))
    assert all(r["provisional"] is False for r in plain["data"])
    both = await read_btc(btc_session(highs, last), include_provisional=True)
    confirmed, candidate = both["data"][:-1], both["data"][-1]
    assert [r["provisional"] for r in confirmed] == [False, False, False]
    assert candidate["provisional"] is True and candidate["kind"] == "high"
    assert candidate["bar_time"] == "2026-12-12T11:00:00Z"
    assert candidate["price"] == str(BASE + 1)
    assert candidate["confirmed_at"] is None
    assert candidate["missing_reason"] == "not_applicable"


@pytest.mark.asyncio
async def test_a_bar_with_unproven_missing_minutes_suppresses_its_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    last = kst(12, 20)
    freeze(monkeypatch, last + 2 * HOUR)
    session = btc_session(GOLDEN, last)
    # collection is only proven up to 18:30 KST: the 19:00/20:00 buckets with
    # missing minutes are "collection_unproven", hence incomplete
    session.routes["FROM public.upbit_minute_collection_coverage"] = [
        {"covered_from": kst(10, 0) - 4 * HOUR, "covered_until": kst(12, 18) + HOUR / 2}
    ]
    response = await read_btc(session)
    assert [r["bar_time"] for r in response["data"]] == [
        "2026-12-10T13:00:00Z",
        "2026-12-10T20:00:00Z",
    ]
    assert {"field": "data", "reason": "incomplete_evidence"} in response["unknowns"]


@pytest.mark.asyncio
async def test_a_missing_hour_breaks_the_window_and_states_missing_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    last = kst(12, 20)
    freeze(monkeypatch, last + 2 * HOUR)
    session = btc_session(GOLDEN, last)
    missing = kst(12, 19)
    session.routes["FROM public.crypto_candles_1m"] = [
        row
        for row in session.routes["FROM public.crypto_candles_1m"]
        if row["time"] != missing
    ]
    response = await read_btc(session)
    assert "2026-12-12T09:00:00Z" not in [r["bar_time"] for r in response["data"]]
    assert {"field": "data", "reason": "missing_data"} in response["unknowns"]


# --------------------------------------------------------------------------
# KR 1h: a pivot window never crosses the session segment
# --------------------------------------------------------------------------
def kr_day(day: int, highs: dict[int, str]) -> list[dict[str, Any]]:
    """Every minute of KRX_REGULAR 09:00-15:30 KST of 2026-11-<day>.

    ``highs`` maps a bucket index (0 = 09:00 ... 6 = 15:00-15:30) to the high of
    that bucket's first minute; every other value is flat at 100.
    """
    rows = []
    for index in range(7):
        bucket_start = kst(day, 9 + index, month=11)
        minutes = 30 if index == 6 else 60
        for offset in range(minutes):
            at = bucket_start + timedelta(minutes=offset)
            top = highs.get(index, "100") if offset == 0 else "100"
            rows.append(
                minute(
                    "005930",
                    at,
                    "100",
                    venue="KRX",
                    high=Decimal(top),
                    low=Decimal("90"),
                    value="1",
                )
            )
    return rows


async def read_kr(rows: list[dict[str, Any]], **kw: Any) -> dict[str, Any]:
    def route(sql: str) -> list[Any]:
        if "MIN(time)" in sql:
            return [{"earliest": EARLIEST}]
        return rows

    response = await read_pivot_levels(
        FakeSession({"FROM public.kr_candles_1m": route}),
        symbol="005930",
        tf="1h",
        from_=date(2026, 11, 25),
        to=date(2026, 11, 26),
        **kw,
    )
    validate(response, "PivotLevelsResponse")
    return response


@pytest.mark.asyncio
async def test_kr_pivot_stays_inside_its_session_segment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    freeze(monkeypatch, datetime(2026, 11, 27, 0, 0, tzinfo=UTC))
    rows = kr_day(25, {3: "130", 6: "150"}) + kr_day(26, {})
    response = await read_kr(rows)
    assert [
        (r["kind"], r["bar_time"], r["price"], r["confirmed_at"], r["session_segment"])
        for r in response["data"]
    ] == [
        # 12:00 KST bar, confirmed when the 14:00-15:00 bar closes (15:00 KST)
        ("high", "2026-11-25T03:00:00Z", "130", "2026-11-25T06:00:00Z", "KRX_REGULAR"),
    ]
    # the 15:00 bucket is the day's highest but the next day cannot confirm it:
    # its right neighbours would be in another session
    assert all(r["bar_time"] != "2026-11-25T06:00:00Z" for r in response["data"])
    assert {r["venue"] for r in response["data"]} == {"KRX"}


@pytest.mark.asyncio
async def test_kr_bucket_with_a_missing_minute_is_incomplete_and_suppresses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    freeze(monkeypatch, datetime(2026, 11, 27, 0, 0, tzinfo=UTC))
    rows = kr_day(25, {3: "130"}) + kr_day(26, {})
    dropped = kst(25, 14, month=11) + timedelta(minutes=5)
    rows = [row for row in rows if row["time"] != dropped]
    response = await read_kr(rows)
    assert response["data"] == []
    assert {"field": "data", "reason": "incomplete_evidence"} in response["unknowns"]


# --------------------------------------------------------------------------
# 1d
# --------------------------------------------------------------------------
def daily(
    symbol: str, at: datetime, high: str, venue: str, **kw: Any
) -> dict[str, Any]:
    return bar_row(
        symbol, at, "100", venue=venue, high=Decimal(high), low=Decimal("90"), **kw
    )


async def read_daily(
    table: str,
    rows: list[dict[str, Any]],
    *,
    symbol: str,
    market: str,
    start: date,
    end: date,
) -> dict[str, Any]:
    response = await read_pivot_levels(
        FakeSession({f"FROM public.{table}": rows}),
        symbol=symbol,
        market=market,
        tf="1d",
        from_=start,
        to=end,
        include_provisional=True,
    )
    validate(response, "PivotLevelsResponse")
    return response


@pytest.mark.asyncio
async def test_crypto_daily_pivot_confirmed_at_is_the_second_right_day_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    freeze(monkeypatch, datetime(2026, 1, 20, 0, 0, tzinfo=UTC))
    days = [datetime(2026, 1, 1 + i, tzinfo=UTC) for i in range(7)]
    highs = ["10", "11", "15", "12", "11", "10", "12"]
    rows = [daily("KRW-BTC", d, h, "upbit") for d, h in zip(days, highs, strict=True)]
    response = await read_daily(
        "crypto_candles_1d",
        rows,
        symbol="KRW-BTC",
        market="crypto",
        start=date(2026, 1, 1),
        end=date(2026, 1, 7),
    )
    confirmed = [r for r in response["data"] if not r["provisional"]]
    assert [
        (r["kind"], r["bar_time"], r["price"], r["confirmed_at"]) for r in confirmed
    ] == [("high", "2026-01-03T00:00:00Z", "15", "2026-01-06T00:00:00Z")]
    assert [r["kind"] for r in response["data"] if r["provisional"]] == ["high"]
    assert all("session_segment" not in r for r in response["data"])


@pytest.mark.asyncio
async def test_us_daily_pivot_is_confirmed_across_an_exchange_holiday(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    freeze(monkeypatch, datetime(2026, 12, 5, 0, 0, tzinfo=UTC))
    # Mon 11-23, Tue 11-24, Wed 11-25 (pivot), Fri 11-27 (Thanksgiving 11-26 closed), Mon 11-30
    sessions = [(23, "10"), (24, "11"), (25, "15"), (27, "12"), (30, "11")]
    rows = [
        daily("SPY", datetime(2026, 11, d, tzinfo=UTC), h, "NYSE") for d, h in sessions
    ]
    response = await read_daily(
        "us_candles_1d",
        rows,
        symbol="SPY",
        market="us",
        start=date(2026, 11, 23),
        end=date(2026, 11, 30),
    )
    (pivot,) = [r for r in response["data"] if not r["provisional"]]
    assert pivot["bar_time"] == "2026-11-25T00:00:00Z" and pivot["price"] == "15"
    # 2026-11-30 regular close 16:00 EST
    assert pivot["confirmed_at"] == "2026-11-30T21:00:00Z"

    gap = [r for r in rows if r["time"].day != 27]  # Fri 11-27 is a session: missing
    gapped = await read_daily(
        "us_candles_1d",
        gap,
        symbol="SPY",
        market="us",
        start=date(2026, 11, 23),
        end=date(2026, 11, 30),
    )
    assert [r for r in gapped["data"] if not r["provisional"]] == []
    assert {"field": "data", "reason": "missing_data"} in gapped["unknowns"]


@pytest.mark.asyncio
async def test_kr_daily_pivot_uses_the_kst_session_and_the_2000_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    freeze(monkeypatch, datetime(2026, 12, 12, 0, 0, tzinfo=UTC))
    # KST midnights: Wed 12-02, Thu 12-03, Fri 12-04 (pivot), Mon 12-07, Tue 12-08
    sessions = [(2, "10"), (3, "11"), (4, "15"), (7, "12"), (8, "11")]
    rows = [
        daily("005930", datetime(2026, 12, d, tzinfo=UTC) - KST_OFFSET, h, "KRX")
        for d, h in sessions
    ]
    response = await read_daily(
        "kr_candles_1d",
        rows,
        symbol="005930",
        market="kr",
        start=date(2026, 12, 2),
        end=date(2026, 12, 8),
    )
    (pivot,) = [r for r in response["data"] if not r["provisional"]]
    assert pivot["bar_time"] == "2026-12-03T15:00:00Z"  # 12-04 00:00 KST
    assert pivot["confirmed_at"] == "2026-12-08T11:00:00Z"  # 12-08 20:00 KST
    assert pivot["venue"] == "KRX"


@pytest.mark.asyncio
async def test_a_daily_bar_without_a_full_ohlc_is_incomplete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    freeze(monkeypatch, datetime(2026, 1, 20, 0, 0, tzinfo=UTC))
    days = [datetime(2026, 1, 1 + i, tzinfo=UTC) for i in range(6)]
    highs = ["10", "11", "15", "12", "11", "10"]
    rows = [daily("KRW-BTC", d, h, "upbit") for d, h in zip(days, highs, strict=True)]
    rows[4]["close"] = None
    response = await read_daily(
        "crypto_candles_1d",
        rows,
        symbol="KRW-BTC",
        market="crypto",
        start=date(2026, 1, 1),
        end=date(2026, 1, 6),
    )
    assert [r for r in response["data"] if not r["provisional"]] == []
    assert {"field": "data", "reason": "incomplete_evidence"} in response["unknowns"]


# --------------------------------------------------------------------------
# request validation
# --------------------------------------------------------------------------
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kwargs",
    [
        {"tf": "4h"},
        {"tf": "1m"},
        {"tf": "1d", "include_provisional": "yes"},
        {"tf": "1d", "market": "forex"},
    ],
)
async def test_unsupported_timeframe_or_flag_is_a_validation_error(
    kwargs: dict[str, Any],
) -> None:
    params: dict[str, Any] = {
        "symbol": "KRW-BTC",
        "from_": date(2026, 1, 1),
        "to": date(2026, 1, 2),
        **kwargs,
    }
    with pytest.raises(RetroReadError) as err:
        await read_pivot_levels(FakeSession(), **params)
    assert err.value.code == "validation_error"
