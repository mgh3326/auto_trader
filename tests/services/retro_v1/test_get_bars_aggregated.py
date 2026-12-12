"""``get_bars`` 15m/1h/4h aggregated from stored 1m rows (hk 8829)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest

from app.services.retro_v1 import aggregated_bars, get_bars, read_get_bars
from tests.services.retro_v1.support import FakeSession, bar_row, validate
from tests.services.retro_v1.test_get_bars_minutes import (
    minute,
    minute_session,
)

pytestmark = pytest.mark.unit

DAY = date(2026, 11, 25)
NEXT_DAY = date(2026, 11, 26)


def utc(hour: int, minute_: int = 0, day: int = 25) -> datetime:
    return datetime(2026, 11, day, hour, minute_, tzinfo=UTC)


def kst(hour: int, minute_: int = 0) -> datetime:
    """A KST wall time of 2026-11-25 as UTC."""
    return utc(hour, minute_) - timedelta(hours=9)


def et(hour: int, minute_: int = 0) -> datetime:
    """An ET (EST, UTC-5) wall time of 2026-11-25 as UTC."""
    return utc(hour, minute_) + timedelta(hours=5)


def crypto_minute(at: datetime, close: str = "100", **kw: Any) -> dict[str, Any]:
    values: dict[str, Any] = {
        "venue": "upbit",
        "source": "upbit_rest",
        "source_event_at": at + timedelta(minutes=1),
    }
    values.update(kw)
    return bar_row("KRW-BTC", at, close, **values)


async def read_crypto(
    rows: list[Any], tf: str, *, routes: dict[str, Any] | None = None
) -> tuple[dict[str, Any], FakeSession]:
    session = FakeSession({"FROM public.crypto_candles_1m": rows, **(routes or {})})
    response = await read_get_bars(
        session, symbol="KRW-BTC", market="crypto", tf=tf, from_=DAY, to=DAY
    )
    validate(response, "GetBarsResponse")
    return response, session


@pytest.mark.asyncio
async def test_crypto_1h_and_4h_are_utc_aligned_and_ohlcv_is_exact() -> None:
    # KST day 2026-11-25 = 2026-11-24T15:00Z .. 2026-11-25T15:00Z
    rows = [
        crypto_minute(utc(15, 30, 24), "90", volume=Decimal("1.5")),  # 12:00Z 4h bucket
        crypto_minute(
            utc(16, 10, 24),
            "100",
            open=Decimal("99.5"),
            high=Decimal("101"),
            low=Decimal("98"),
            volume=Decimal("2"),
        ),
        crypto_minute(
            utc(19, 59, 24),
            "103",
            open=Decimal("102"),
            high=Decimal("104"),
            low=Decimal("101.5"),
            volume=Decimal("0.25"),
        ),
        crypto_minute(utc(20, 0, 24), "105", volume=Decimal("3")),
    ]
    four_h, _ = await read_crypto(rows, "4h")
    # the 12:00Z bucket starts before the window: not returned
    assert [r["time"] for r in four_h["data"]] == [
        "2026-11-24T16:00:00Z",
        "2026-11-24T20:00:00Z",
    ]
    first = four_h["data"][0]
    assert first["open_price"] == "99.5"  # first present minute's open
    assert first["high_price"] == "104" and first["low_price"] == "98"
    assert first["close_price"] == "103"  # last present minute's close
    assert first["quantity"] == "2.25"
    assert first["minutes_expected"] == 240 and first["minutes_present"] == 2
    assert first["venue"] == "upbit" and first["source"] == "upbit_rest"

    one_h, _ = await read_crypto(rows, "1h")
    assert [r["time"] for r in one_h["data"]] == [
        "2026-11-24T15:00:00Z",
        "2026-11-24T16:00:00Z",
        "2026-11-24T19:00:00Z",
        "2026-11-24T20:00:00Z",
    ]
    assert all(r["minutes_expected"] == 60 for r in one_h["data"])

    fifteen, _ = await read_crypto(rows, "15m")
    assert [r["time"] for r in fifteen["data"]][:2] == [
        "2026-11-24T15:30:00Z",
        "2026-11-24T16:00:00Z",
    ]
    assert all(r["minutes_expected"] == 15 for r in fifteen["data"])


@pytest.mark.asyncio
async def test_aggregation_reads_only_1m_rows_never_daily() -> None:
    _, session = await read_crypto([crypto_minute(utc(16, 10, 24))], "1h")
    issued = [s for s in session.statements if "candles" in s]
    assert issued and all("crypto_candles_1m" in s for s in issued)
    assert not any("candles_1d" in s for s in session.statements)


@pytest.mark.asyncio
async def test_kr_krx_regular_buckets_start_at_0900_and_the_last_is_short() -> None:
    rows = [
        minute("005930", kst(9, 0), "71000", venue="KRX", value="100"),
        minute("005930", kst(9, 59), "71100", venue="KRX", value="200"),
        minute("005930", kst(10, 0), "71200", venue="KRX", value="300"),
        minute("005930", kst(15, 0), "71300", venue="KRX", value="400"),
        minute("005930", kst(15, 29), "71400", venue="KRX", value="500"),
    ]
    session = minute_session("kr_candles_1m", rows)
    response = await read_get_bars(session, symbol="005930", tf="1h", from_=DAY, to=DAY)
    validate(response, "GetBarsResponse")
    data = response["data"]
    assert [r["time"] for r in data] == [
        "2026-11-25T00:00:00Z",  # 09:00 KST
        "2026-11-25T01:00:00Z",
        "2026-11-25T06:00:00Z",  # 15:00 KST
    ]
    assert data[0]["minutes_expected"] == 60 and data[0]["minutes_present"] == 2
    assert data[0]["session_segment"] == "KRX_REGULAR"
    assert data[0]["value"] == "300"  # every minute's value known: summed
    # 15:00-15:30 is a 30 minute bucket
    assert data[2]["minutes_expected"] == 30 and data[2]["minutes_present"] == 2
    assert data[2]["close_price"] == "71400"
    assert "coverage_reason" not in data[2]  # kr/us carry no crypto coverage reason

    four = await read_get_bars(session, symbol="005930", tf="4h", from_=DAY, to=DAY)
    assert [(r["time"], r["minutes_expected"]) for r in four["data"]] == [
        ("2026-11-25T00:00:00Z", 240),  # 09:00-13:00
        ("2026-11-25T04:00:00Z", 150),  # 13:00-15:30, cut at the segment end
    ]


@pytest.mark.asyncio
async def test_kr_ntx_and_krx_are_separate_buckets_and_segments_do_not_mix() -> None:
    rows = [
        minute("005930", kst(9, 0), "71000", venue="KRX"),
        minute(
            "005930",
            kst(9, 0),
            "71010",
            venue="NTX",
            session_segment="NXT_OVERLAP",
            source="TOSS",
        ),
        minute(
            "005930",
            kst(15, 40),
            "71020",
            venue="NTX",
            session_segment="NXT_POST",
            source="TOSS",
        ),
    ]
    session = minute_session("kr_candles_1m", rows)
    response = await read_get_bars(session, symbol="005930", tf="1h", from_=DAY, to=DAY)
    validate(response, "GetBarsResponse")
    got = [
        (r["time"], r["venue"], r["session_segment"], r["minutes_expected"])
        for r in response["data"]
    ]
    assert got == [
        ("2026-11-25T00:00:00Z", "KRX", "KRX_REGULAR", 60),
        ("2026-11-25T00:00:00Z", "NTX", "NXT_OVERLAP", 60),
        ("2026-11-25T06:40:00Z", "NTX", "NXT_POST", 60),  # starts at 15:40 KST
    ]


@pytest.mark.asyncio
async def test_us_regular_starts_at_0930_et_and_post_has_its_own_buckets() -> None:
    rows = [
        minute("AAPL", et(9, 30), "200", venue="NASD", session_segment="US_REGULAR"),
        minute("AAPL", et(10, 29), "201", venue="NASD", session_segment="US_REGULAR"),
        minute("AAPL", et(10, 30), "202", venue="NASD", session_segment="US_REGULAR"),
        minute("AAPL", et(16, 0), "203", venue="NASD", session_segment="US_POST"),
        minute("AAPL", et(19, 59), "204", venue="NASD", session_segment="US_POST"),
    ]
    session = minute_session(
        "us_candles_1m", rows, earliest=datetime(2026, 11, 17, 9, tzinfo=UTC)
    )
    one_h = await read_get_bars(
        session, symbol="AAPL", market="us", tf="1h", from_=DAY, to=NEXT_DAY
    )
    validate(one_h, "GetBarsResponse")
    assert [(r["time"], r["session_segment"]) for r in one_h["data"]] == [
        ("2026-11-25T14:30:00Z", "US_REGULAR"),  # 09:30 ET
        ("2026-11-25T15:30:00Z", "US_REGULAR"),  # 10:30 ET
        ("2026-11-25T21:00:00Z", "US_POST"),  # 16:00 ET
        ("2026-11-26T00:00:00Z", "US_POST"),  # 19:00 ET
    ]
    assert one_h["data"][0]["minutes_present"] == 2
    four = await read_get_bars(
        session, symbol="AAPL", market="us", tf="4h", from_=DAY, to=NEXT_DAY
    )
    post = [r for r in four["data"] if r["session_segment"] == "US_POST"]
    assert len(post) == 1 and post[0]["minutes_expected"] == 240  # 16:00-20:00 ET


@pytest.mark.asyncio
async def test_us_day_market_and_unknown_segments_are_reported_not_guessed() -> None:
    rows = [
        minute(
            "AAPL", et(21, 0), "1", venue="TOSS_INTEGRATED", session_segment="US_DAY"
        ),
        minute("AAPL", et(9, 30), "2", venue="NASD", session_segment="US_REGULAR"),
    ]
    session = minute_session(
        "us_candles_1m", rows, earliest=datetime(2026, 11, 17, 9, tzinfo=UTC)
    )
    response = await read_get_bars(
        session, symbol="AAPL", market="us", tf="1h", from_=DAY, to=NEXT_DAY
    )
    validate(response, "GetBarsResponse")
    assert [r["session_segment"] for r in response["data"]] == ["US_REGULAR"]
    assert {"field": "data", "reason": "unsupported"} in response["unknowns"]


@pytest.mark.asyncio
async def test_a_bucket_that_has_not_ended_is_not_returned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    frozen = utc(1, 30)  # 10:30 KST

    class Frozen(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
            return frozen

    monkeypatch.setattr(get_bars, "datetime", Frozen)
    rows = [
        minute("005930", kst(9, 5), "1", venue="KRX"),
        minute("005930", kst(10, 5), "2", venue="KRX"),
    ]
    session = minute_session("kr_candles_1m", rows)
    response = await read_get_bars(session, symbol="005930", tf="1h", from_=DAY, to=DAY)
    validate(response, "GetBarsResponse")
    # 09:00-10:00 closed at 10:30; 10:00-11:00 is still forming
    assert [r["time"] for r in response["data"]] == ["2026-11-25T00:00:00Z"]
    assert response["total"] == 1


@pytest.mark.asyncio
async def test_crypto_missing_minutes_are_collection_unproven_without_coverage() -> (
    None
):
    rows = [crypto_minute(utc(16, m, 24)) for m in (0, 1, 2)]
    response, session = await read_crypto(rows, "1h")
    row = response["data"][0]
    assert (row["minutes_expected"], row["minutes_present"]) == (60, 3)
    assert row["coverage_reason"] == "collection_unproven"
    assert any("upbit_minute_collection_coverage" in s for s in session.statements)


@pytest.mark.asyncio
async def test_crypto_missing_minutes_are_no_trade_when_collection_is_proven() -> None:
    rows = [crypto_minute(utc(16, m, 24)) for m in (0, 1, 2)]
    coverage = [{"covered_from": utc(15, 0, 24), "covered_until": utc(17, 0, 24)}]
    response, _ = await read_crypto(
        rows, "1h", routes={"FROM public.upbit_minute_collection_coverage": coverage}
    )
    assert response["data"][0]["coverage_reason"] == "no_trade_minutes"


@pytest.mark.asyncio
async def test_coverage_that_does_not_span_the_whole_bucket_is_unproven() -> None:
    rows = [crypto_minute(utc(16, m, 24)) for m in (0, 1, 2)]
    coverage = [{"covered_from": utc(15, 0, 24), "covered_until": utc(16, 30, 24)}]
    response, _ = await read_crypto(
        rows, "1h", routes={"FROM public.upbit_minute_collection_coverage": coverage}
    )
    assert response["data"][0]["coverage_reason"] == "collection_unproven"


@pytest.mark.asyncio
async def test_full_bucket_has_no_coverage_reason_and_no_coverage_read() -> None:
    rows = [crypto_minute(utc(16, m, 24)) for m in range(60)]
    response, session = await read_crypto(rows, "1h")
    row = response["data"][0]
    assert row["minutes_present"] == row["minutes_expected"] == 60
    assert "coverage_reason" not in row
    assert not any("upbit_minute_collection_coverage" in s for s in session.statements)


@pytest.mark.asyncio
async def test_unreadable_coverage_is_unproven_and_reported() -> None:
    from tests.services.retro_v1.support import operational_error

    rows = [crypto_minute(utc(16, 0, 24))]
    response, _ = await read_crypto(
        rows,
        "1h",
        routes={"FROM public.upbit_minute_collection_coverage": operational_error()},
    )
    assert response["data"][0]["coverage_reason"] == "collection_unproven"
    assert {"field": "coverage", "reason": "upstream_error"} in response["unknowns"]


@pytest.mark.asyncio
async def test_value_is_summed_only_when_every_minute_states_one() -> None:
    rows = [
        minute("005930", kst(9, 0), "1", venue="KRX", value="10"),
        minute("005930", kst(9, 1), "2", venue="KRX", value=None),
    ]
    session = minute_session("kr_candles_1m", rows)
    response = await read_get_bars(
        session, symbol="005930", tf="15m", from_=DAY, to=DAY
    )
    validate(response, "GetBarsResponse")
    row = response["data"][0]
    assert "value" not in row and row["value_reason"] == "unavailable"


@pytest.mark.asyncio
async def test_mixed_sources_are_null_with_a_reason() -> None:
    rows = [
        crypto_minute(utc(16, 0, 24), source="upbit_rest"),
        crypto_minute(utc(16, 1, 24), source="upbit_ws"),
    ]
    response, _ = await read_crypto(rows, "15m")
    row = response["data"][0]
    assert row["source"] is None and row["missing_reason"] == "source_mixed"


@pytest.mark.asyncio
async def test_truncated_minute_read_drops_the_incomplete_tail_bucket(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(aggregated_bars, "MINUTE_ROW_CAP", 3)
    rows = [crypto_minute(utc(16, m, 24)) for m in (0, 1, 2)]
    rows += [crypto_minute(utc(17, 0, 24))]
    response, _ = await read_crypto(rows[:3], "1h")
    # cap reached: the 16:00 bucket may be missing minutes, so it is dropped
    assert response["data"] == []
    assert response["total"] is None
    assert {"field": "data", "reason": "incomplete_evidence"} in response["unknowns"]


@pytest.mark.asyncio
async def test_1m_and_1d_rows_carry_no_aggregation_fields() -> None:
    response, _ = await read_crypto([crypto_minute(utc(16, 0, 24))], "1m")
    row = response["data"][0]
    assert not {"minutes_expected", "minutes_present", "coverage_reason"} & set(row)
    daily = FakeSession({"FROM public.crypto_candles_1d": [crypto_minute(utc(0))]})
    out = await read_get_bars(
        daily, symbol="KRW-BTC", market="crypto", tf="1d", from_=DAY, to=DAY
    )
    assert not {"minutes_expected", "minutes_present", "coverage_reason"} & set(
        out["data"][0]
    )


@pytest.mark.asyncio
async def test_5m_and_60m_stay_unsupported() -> None:
    for tf in ("5m", "60m"):
        response, _ = await read_crypto([], tf)
        assert response["data"] == []
        assert {"field": "data", "reason": "unsupported"} in response["unknowns"]
