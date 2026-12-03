"""hk 8192: a KR regular-session quote never reports fresh with a date-only price.

Observed on 2026-12-03 (dots verification): ``get_quote`` for a KR symbol during
the KRX regular session returned ``price_freshness: fresh`` while ``price_as_of``
was the KST midnight of the session date. The KIS daily chart carries only the
date, so that midnight is not a trade time. These tests drive the real quote path
with fake KIS responses shaped like the live ones (daily chart rows with a date
only, minute chart rows with a provider minute start).

Acceptance (hk 8192): the trade time comes from the provider's minute chart
(minute precision); ``received_at`` and ``session_date`` are separate fields;
a date-only value is ``price_as_of_kind: date_only`` and not fresh.
"""

from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from app.mcp_server.tooling import market_data_quotes
from app.services import kr_quote_price

KST = ZoneInfo("Asia/Seoul")
# Regular session, 2026-11-25 (Wednesday): trading date is the daily row date.
NOW = dt.datetime(2026, 11, 25, 10, 31, 20, tzinfo=KST)


def _daily_frame_today_midnight() -> pd.DataFrame:
    """KIS daily chart: the last row is today's session, date only (no time)."""
    return pd.DataFrame(
        [
            {
                "date": "2026-11-24",
                "open": 98.0,
                "high": 100.0,
                "low": 97.0,
                "close": 99.0,
                "volume": 900,
                "value": 89100.0,
            },
            {
                "date": "2026-11-25",
                "open": 99.0,
                "high": 101.0,
                "low": 98.0,
                "close": 100.5,
                "volume": 4200,
                "value": 422100.0,
            },
        ]
    )


def _minute_frame(rows: list[tuple[str, float, int]]) -> pd.DataFrame:
    """KIS minute chart rows: (bar start 'YYYY-MM-DD HH:MM', close, volume)."""
    frame = []
    for start, close, volume in rows:
        stamp = pd.Timestamp(start)
        frame.append(
            {
                "datetime": stamp,
                "date": stamp.date(),
                "time": stamp.time(),
                "open": close,
                "high": close,
                "low": close,
                "close": close,
                "volume": volume,
                "value": close * volume,
            }
        )
    return pd.DataFrame(frame)


class _KISRegular:
    """Fake KIS client: daily chart always; minute chart is the variable part."""

    def __init__(self, minute: pd.DataFrame | None):
        self._minute = minute

    async def inquire_daily_itemchartprice(self, code, market, n):
        return _daily_frame_today_midnight()

    async def inquire_minute_chart(self, code, market, time_unit, n):
        assert market == "J"
        if self._minute is None:
            raise RuntimeError("minute chart unavailable in this fixture")
        return self._minute


def _setup(monkeypatch, *, minute: pd.DataFrame | None) -> None:
    async def none_session(data_state, *, now=None):
        return None

    async def no_tradability(symbols, db=None):
        return {}

    async def krx_after_lookup_failed(symbols, db=None):
        raise RuntimeError("no capability table in unit test")

    monkeypatch.setattr(market_data_quotes, "KISClient", lambda: _KISRegular(minute))
    monkeypatch.setattr(market_data_quotes, "now_kst", lambda: NOW)
    monkeypatch.setattr(
        market_data_quotes, "kr_market_data_state", lambda *a, **k: "fresh"
    )
    monkeypatch.setattr(market_data_quotes, "_nxt_quote_session", none_session)
    monkeypatch.setattr(market_data_quotes, "get_kr_nxt_tradability", no_tradability)
    monkeypatch.setattr(
        market_data_quotes, "get_kr_krx_after_tradability", krx_after_lookup_failed
    )


@pytest.mark.asyncio
async def test_kr_quote_regular_fresh_price_carries_provider_trade_time(monkeypatch):
    """Fails on origin/main: price_as_of was the 00:00 KST date-only midnight."""
    minute = _minute_frame(
        [
            ("2026-11-25 10:28", 100.0, 1200),
            ("2026-11-25 10:29", 100.5, 0),  # no trade: never the last trade
            ("2026-11-25 10:30", 100.5, 800),
        ]
    )
    _setup(monkeypatch, minute=minute)

    quote = await market_data_quotes._get_quote_impl("005930", "kr")

    assert quote["data_state"] == "fresh"
    assert quote["price_as_of"] == "2026-11-25T10:30:00+09:00"
    assert quote["price_as_of_kind"] == "time"
    assert quote["last_trade_at"] == "2026-11-25T10:30:00+09:00"
    assert quote["price_freshness"] == "fresh"
    assert quote["price_usable"] is True
    assert quote["session_date"] == "2026-11-25"
    assert quote["received_at"] == NOW.isoformat()
    # The trade time is a minute start, never midnight of the session date.
    assert not quote["price_as_of"].endswith("T00:00:00+09:00")


@pytest.mark.asyncio
async def test_kr_quote_regular_without_trade_time_is_date_only_not_fresh(
    monkeypatch,
):
    """Fails on origin/main: the date-only midnight read as fresh for today."""
    _setup(monkeypatch, minute=None)

    quote = await market_data_quotes._get_quote_impl("005930", "kr")

    assert quote["price_as_of"] == "2026-11-25T00:00:00+09:00"
    assert quote["price_as_of_kind"] == "date_only"
    assert quote["last_trade_at"] is None
    assert quote["price_freshness"] != "fresh"
    assert quote["is_stale_price"] is True
    assert quote["price_usable"] is False
    assert quote["price_unavailable_reason"] == "date_only_price_asof"
    assert quote["session_date"] == "2026-11-25"
    assert quote["received_at"] == NOW.isoformat()


@pytest.mark.asyncio
async def test_kr_quote_regular_trade_on_another_day_is_not_taken(monkeypatch):
    """A minute bar from the prior session is not this session's trade time."""
    minute = _minute_frame([("2026-11-24 15:20", 99.0, 500)])
    _setup(monkeypatch, minute=minute)

    quote = await market_data_quotes._get_quote_impl("005930", "kr")

    assert quote["price_as_of_kind"] == "date_only"
    assert quote["last_trade_at"] is None
    assert quote["price_freshness"] != "fresh"
    assert quote["price_usable"] is False


@pytest.mark.asyncio
async def test_kr_quote_regular_trade_after_now_is_not_taken(monkeypatch):
    """A bar starting after the receipt clock is not an observed trade."""
    minute = _minute_frame([("2026-11-25 10:40", 101.0, 300)])
    _setup(monkeypatch, minute=minute)

    quote = await market_data_quotes._get_quote_impl("005930", "kr")

    assert quote["price_as_of_kind"] == "date_only"
    assert quote["last_trade_at"] is None
    assert quote["price_freshness"] != "fresh"


def test_regular_trade_time_requires_session_date_and_not_future():
    trade = kr_quote_price.LastTrade(
        venue="krx",
        price=100.0,
        traded_at=dt.datetime(2026, 11, 25, 10, 30, tzinfo=KST),
    )
    session = dt.date(2026, 11, 25)
    got = market_data_quotes._regular_kr_trade_time(
        trade, session_date=session, now=NOW
    )
    assert got == dt.datetime(2026, 11, 25, 10, 30, tzinfo=KST)
    assert (
        market_data_quotes._regular_kr_trade_time(trade, session_date=None, now=NOW)
        is None
    )
    assert (
        market_data_quotes._regular_kr_trade_time(None, session_date=session, now=NOW)
        is None
    )
