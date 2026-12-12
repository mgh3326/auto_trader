from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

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
            "to": (newest - timedelta(days=199)).strftime("%Y-%m-%dT%H:%M:%S"),
        },
        {
            "market": "KRW-BTC",
            "count": 20,
            "to": (newest - timedelta(days=399)).strftime("%Y-%m-%dT%H:%M:%S"),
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
            _descending_page(newest, 3),
            [
                _candle(newest - timedelta(days=2)),
                _candle(newest - timedelta(days=3)),
                _candle(newest - timedelta(days=4)),
            ],
        ]
    )
    monkeypatch.setattr(upbit, "_request_json", request)

    frame = await upbit._fetch_ohlcv_raw("KRW-BTC", days=201, period="day")

    assert request.await_count == 2
    assert len(frame) == 5
    assert frame["date"].is_unique


@pytest.mark.asyncio
async def test_small_daily_horizon_keeps_one_existing_request(monkeypatch):
    request = AsyncMock(return_value=_descending_page(datetime(2026, 12, 11, tzinfo=UTC), 5))
    monkeypatch.setattr(upbit, "_request_json", request)

    await upbit._fetch_ohlcv_raw("KRW-BTC", days=5, period="day")

    request.assert_awaited_once_with(
        f"{upbit.UPBIT_REST}/candles/days", {"market": "KRW-BTC", "count": 5}
    )
