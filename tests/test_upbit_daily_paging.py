from datetime import UTC, date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pandas as pd
import pytest

from app.services.brokers.upbit import client as upbit


def _candle(start: datetime) -> dict[str, object]:
    return {
        "candle_date_time_utc": start.strftime("%Y-%m-%dT%H:%M:%S"),
        "candle_date_time_kst": (start + timedelta(hours=9)).strftime(
            "%Y-%m-%dT%H:%M:%S"
        ),
        "opening_price": 100,
        "high_price": 110,
        "low_price": 90,
        "trade_price": 105,
        "candle_acc_trade_volume": 1,
        "candle_acc_trade_price": 105,
    }


def _descending_page(newest: datetime, count: int) -> list[dict[str, object]]:
    return [_candle(newest - timedelta(days=offset)) for offset in range(count)]


@pytest.mark.asyncio
async def test_420_daily_candles_page_back_with_exclusive_utc_cursors(monkeypatch):
    newest = datetime(2026, 12, 11, tzinfo=UTC)
    pages = [
        _descending_page(newest, 200),
        _descending_page(newest - timedelta(days=200), 200),
        _descending_page(newest - timedelta(days=400), 20),
    ]
    request = AsyncMock(side_effect=pages)
    monkeypatch.setattr(upbit, "_request_json", request)

    frame = await upbit._fetch_ohlcv_raw("KRW-BTC", days=420, period="day")

    assert len(frame) == 420
    assert request.await_count == 3
    assert [call.args[1] for call in request.await_args_list] == [
        {"market": "KRW-BTC", "count": 200},
        {
            "market": "KRW-BTC",
            "count": 200,
            "to": (newest - timedelta(days=199)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
        {
            "market": "KRW-BTC",
            "count": 20,
            "to": (newest - timedelta(days=399)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
    ]


@pytest.mark.asyncio
async def test_daily_paging_stops_after_a_short_page(monkeypatch):
    newest = datetime(2026, 12, 11, tzinfo=UTC)
    request = AsyncMock(
        side_effect=[
            _descending_page(newest, 200),
            _descending_page(newest - timedelta(days=200), 17),
        ]
    )
    monkeypatch.setattr(upbit, "_request_json", request)

    frame = await upbit._fetch_ohlcv_raw("KRW-NEW", days=420, period="day")

    assert len(frame) == 217
    assert request.await_count == 2


@pytest.mark.asyncio
async def test_daily_paging_deduplicates_overlapping_candle_times(monkeypatch):
    newest = datetime(2026, 12, 11, tzinfo=UTC)
    request = AsyncMock(
        side_effect=[
            _descending_page(newest, 200),
            _descending_page(newest - timedelta(days=199), 200),
            _descending_page(newest - timedelta(days=399), 21),
        ]
    )
    monkeypatch.setattr(upbit, "_request_json", request)

    frame = await upbit._fetch_ohlcv_raw("KRW-BTC", days=420, period="day")

    assert request.await_count == 3
    assert len(frame) == 420
    assert frame["date"].is_unique


@pytest.mark.asyncio
async def test_small_daily_horizon_keeps_one_existing_request(monkeypatch):
    request = AsyncMock(
        return_value=_descending_page(datetime(2026, 12, 11, tzinfo=UTC), 5)
    )
    monkeypatch.setattr(upbit, "_request_json", request)

    await upbit._fetch_ohlcv_raw("KRW-BTC", days=5, period="day")

    request.assert_awaited_once_with(
        f"{upbit.UPBIT_REST}/candles/days", {"market": "KRW-BTC", "count": 5}
    )


@pytest.mark.asyncio
async def test_large_daily_horizon_bypasses_the_bounded_cache(monkeypatch):
    cache = SimpleNamespace(
        get_closed_candles=AsyncMock(),
        get_last_closed_bucket_kst=lambda _period, _now: datetime(2026, 12, 11).date(),
    )
    raw_fetch = AsyncMock(
        return_value=pd.DataFrame(
            {
                "date": [datetime(2026, 12, 11).date()],
                "open": [100],
                "high": [110],
                "low": [90],
                "close": [105],
                "volume": [1],
                "value": [105],
            }
        )
    )
    monkeypatch.setattr(upbit, "_get_upbit_ohlcv_cache_service", lambda: cache)
    monkeypatch.setattr(upbit, "_fetch_ohlcv_raw", raw_fetch)
    monkeypatch.setattr(upbit.settings, "upbit_ohlcv_cache_enabled", True)

    await upbit.fetch_ohlcv("KRW-BTC", days=420, period="day")

    cache.get_closed_candles.assert_not_awaited()
    raw_fetch.assert_awaited_once_with(
        market="KRW-BTC",
        days=420,
        period="day",
        end_date=datetime(2026, 12, 12, tzinfo=UTC),
    )


@pytest.mark.asyncio
async def test_paged_daily_cutoff_normalizes_aware_end_date_to_utc(monkeypatch):
    request = AsyncMock(return_value=[])
    monkeypatch.setattr(upbit, "_request_json", request)
    end_date = datetime(2026, 12, 11, 9, tzinfo=timezone(timedelta(hours=9)))

    await upbit._fetch_ohlcv_raw("KRW-BTC", days=420, period="day", end_date=end_date)

    request.assert_awaited_once_with(
        f"{upbit.UPBIT_REST}/candles/days",
        {"market": "KRW-BTC", "count": 200, "to": "2026-12-11T00:00:00Z"},
    )


@pytest.mark.asyncio
async def test_one_candle_remainder_allows_one_boundary_overlap(monkeypatch):
    newest = datetime(2026, 12, 11, tzinfo=UTC)
    requests: list[dict[str, object]] = []
    previous_oldest: datetime | None = None

    async def fetch_page(_url: str, params: dict[str, object]):
        nonlocal previous_oldest
        requests.append(params)
        page_count = int(params["count"])
        if previous_oldest is None:
            page = _descending_page(newest, page_count)
        elif page_count == 200:
            page = _descending_page(previous_oldest - timedelta(days=1), page_count)
        elif page_count == 2:
            page = [
                _candle(previous_oldest),
                _candle(previous_oldest - timedelta(days=1)),
            ]
        else:
            page = [_candle(previous_oldest)]
        previous_oldest = min(
            datetime.strptime(
                str(row["candle_date_time_utc"]), "%Y-%m-%dT%H:%M:%S"
            ).replace(tzinfo=UTC)
            for row in page
        )
        return page

    monkeypatch.setattr(upbit, "_request_json", fetch_page)

    frame = await upbit._fetch_ohlcv_raw("KRW-BTC", days=401, period="day")

    assert [params["count"] for params in requests] == [200, 200, 2]
    assert len(frame) == 401
    assert frame["date"].is_unique


@pytest.mark.asyncio
async def test_large_daily_fetch_freezes_closed_boundary_across_utc_rollover(
    monkeypatch,
):
    before_rollover = datetime(2026, 12, 11, 23, 59, 59, tzinfo=UTC)
    after_rollover = datetime(2026, 12, 12, 0, 0, 2, tzinfo=UTC)
    closed_date = date(2026, 12, 10)

    class MovingClock(datetime):
        current = before_rollover

        @classmethod
        def now(cls, tz=None):
            return (
                cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)
            )

    cache = SimpleNamespace(
        get_closed_candles=AsyncMock(),
        get_last_closed_bucket_kst=lambda _period, now=None: (
            closed_date
            if (now or MovingClock.current) < after_rollover
            else date(2026, 12, 11)
        ),
    )
    request_params: list[dict[str, object]] = []
    previous_oldest: datetime | None = None

    async def fetch_page(_url: str, params: dict[str, object]):
        nonlocal previous_oldest
        request_params.append(params)
        count = int(params["count"])
        if previous_oldest is None:
            # The capped request excludes the current, still-open UTC day.
            newest = (
                datetime(2026, 12, 10, tzinfo=UTC)
                if "to" in params
                else datetime(2026, 12, 11, tzinfo=UTC)
            )
        else:
            newest = previous_oldest - timedelta(days=1)
        page = _descending_page(newest, count)
        previous_oldest = newest - timedelta(days=count - 1)
        MovingClock.current = after_rollover
        return page

    monkeypatch.setattr(upbit, "datetime", MovingClock)
    monkeypatch.setattr(upbit, "_get_upbit_ohlcv_cache_service", lambda: cache)
    monkeypatch.setattr(upbit.settings, "upbit_ohlcv_cache_enabled", True)
    monkeypatch.setattr(upbit, "_request_json", fetch_page)

    frame = await upbit.fetch_ohlcv("KRW-BTC", days=420, period="day")

    assert len(frame) == 420
    assert max(frame["date"]) == closed_date
    assert request_params[0]["to"] == "2026-12-11T00:00:00Z"
