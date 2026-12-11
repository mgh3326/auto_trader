from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

from app.services.daily_candles.repository import MarketKey


def _make_row(
    symbol: str, partition: str, t: datetime, close: float, source: str = "kis"
):
    from app.services.daily_candles.repository import DailyCandleRow

    return DailyCandleRow(
        time_utc=t,
        symbol=symbol,
        partition=partition,
        open=close - 1.0,
        high=close + 0.5,
        low=close - 1.5,
        close=close,
        adj_close=None,
        volume=1000.0,
        value=close * 1000.0,
        source=source,
    )


class TestCacheFirstReadPath:
    @pytest.mark.asyncio
    async def test_crypto_db_hit_uses_canonical_upbit_partition(self):
        from app.mcp_server.tooling.market_data_indicators import (
            _fetch_ohlcv_for_indicators,
        )

        rows = [
            _make_row(
                "KRW-BTC",
                "upbit_krw",
                datetime.now(UTC) - timedelta(days=i),
                100_000_000.0 + i,
                source="upbit",
            )
            for i in range(10)
        ]
        session = MagicMock()

        class SessionFactory:
            async def __aenter__(self) -> object:
                return session

            async def __aexit__(self, *args: object) -> None:
                return None

        fetch_recent = AsyncMock(return_value=list(reversed(rows)))
        with (
            patch("app.core.db.AsyncSessionLocal", return_value=SessionFactory()),
            patch(
                "app.services.daily_candles.repository.DailyCandlesRepository.fetch_recent",
                new=fetch_recent,
            ),
            patch(
                "app.mcp_server.tooling.market_data_indicators._cache_is_fresh_crypto",
                return_value=True,
            ),
            patch(
                "app.mcp_server.tooling.market_data_indicators.upbit_service.fetch_ohlcv",
                new=AsyncMock(),
            ) as upbit_fetch,
        ):
            df = await _fetch_ohlcv_for_indicators("KRW-BTC", "crypto", count=10)

        assert len(df) == 10
        fetch_recent.assert_awaited_once_with(
            market=MarketKey.CRYPTO,
            symbol="KRW-BTC",
            partition="upbit_krw",
            count=10,
        )
        upbit_fetch.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_crypto_live_miss_writes_canonical_upbit_partition(self):
        from app.mcp_server.tooling.market_data_indicators import (
            _fetch_ohlcv_for_indicators,
        )

        frame = pd.DataFrame(
            {
                "date": pd.date_range("2026-06-01", periods=2, freq="D"),
                "open": [100.0, 101.0],
                "high": [102.0, 103.0],
                "low": [99.0, 100.0],
                "close": [101.0, 102.0],
                "volume": [10.0, 11.0],
                "value": [1010.0, 1122.0],
            }
        )
        session = MagicMock()
        session.commit = AsyncMock()

        class SessionFactory:
            async def __aenter__(self) -> object:
                return session

            async def __aexit__(self, *args: object) -> None:
                return None

        upsert = AsyncMock(return_value=2)
        with (
            patch("app.core.db.AsyncSessionLocal", return_value=SessionFactory()),
            patch(
                "app.services.daily_candles.repository.DailyCandlesRepository.fetch_recent",
                new=AsyncMock(return_value=[]),
            ),
            patch(
                "app.services.daily_candles.repository.DailyCandlesRepository.upsert_rows",
                new=upsert,
            ),
            patch(
                "app.mcp_server.tooling.market_data_indicators.upbit_service.fetch_ohlcv",
                new=AsyncMock(return_value=frame),
            ),
        ):
            df = await _fetch_ohlcv_for_indicators("KRW-BTC", "crypto", count=2)

        assert len(df) == 2
        upsert.assert_awaited_once()
        assert upsert.await_args.kwargs["market"] is MarketKey.CRYPTO
        assert {row.partition for row in upsert.await_args.kwargs["rows"]} == {
            "upbit_krw"
        }
        session.commit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_kr_db_hit_skips_external_api(self):
        """When DB has fresh, sufficient rows, KIS is not called."""
        from app.mcp_server.tooling.market_data_indicators import (
            _fetch_ohlcv_for_indicators,
        )

        # Fresh = newest row is "today" relative to a deterministic now.
        today = datetime.now(UTC).replace(hour=12, minute=0, second=0, microsecond=0)
        db_rows = [
            _make_row("005930", "KRX", today - timedelta(days=i), 70000.0 + i)
            for i in range(10)
        ]

        with (
            patch(
                "app.services.daily_candles.repository.DailyCandlesRepository.fetch_recent",
                new=AsyncMock(return_value=list(reversed(db_rows))),
            ),
            patch(
                "app.mcp_server.tooling.market_data_indicators._cache_is_fresh_equity",
                return_value=True,
            ),
            patch(
                "app.services.daily_candles.kis_daily_fetcher.fetch_kr_daily_unclamped",
                new=AsyncMock(),
            ) as mock_kis,
        ):
            df = await _fetch_ohlcv_for_indicators("005930", "equity_kr", count=10)

        assert len(df) == 10
        mock_kis.assert_not_called()  # DB hit avoided the external API entirely

    @pytest.mark.asyncio
    async def test_kr_db_miss_falls_back_to_kis_and_upserts(self):
        """When DB is empty, KIS is called and the result is upserted."""
        from app.mcp_server.tooling.market_data_indicators import (
            _fetch_ohlcv_for_indicators,
        )

        kis_frame = pd.DataFrame(
            {
                "date": pd.date_range("2025-12-01", periods=200, freq="B"),
                "open": [70000.0] * 200,
                "high": [71000.0] * 200,
                "low": [69500.0] * 200,
                "close": [70500.0] * 200,
                "volume": [100000] * 200,
                "value": [7050000000] * 200,
            }
        )

        with (
            patch(
                "app.services.daily_candles.repository.DailyCandlesRepository.fetch_recent",
                new=AsyncMock(return_value=[]),
            ),
            patch(
                "app.services.daily_candles.kis_daily_fetcher.fetch_kr_daily_unclamped",
                new=AsyncMock(return_value=kis_frame),
            ) as mock_kis,
            patch(
                "app.services.daily_candles.repository.DailyCandlesRepository.upsert_rows",
                new=AsyncMock(return_value=200),
            ) as mock_upsert,
        ):
            df = await _fetch_ohlcv_for_indicators("005930", "equity_kr", count=200)

        mock_kis.assert_awaited_once()
        mock_upsert.assert_awaited_once()
        assert len(df) >= 200


class TestCacheFirstKrSettlement:
    """hk 7647: the indicator read-through must not store a same-day KR bar."""

    @staticmethod
    def _frame(days: list[datetime]) -> pd.DataFrame:
        return pd.DataFrame(
            {
                "date": days,
                "open": [70000.0] * len(days),
                "high": [71000.0] * len(days),
                "low": [69500.0] * len(days),
                "close": [70500.0] * len(days),
                "volume": [1000] * len(days),
                "value": [70500000.0] * len(days),
            }
        )

    @pytest.mark.asyncio
    async def test_same_day_bar_is_not_written_but_is_returned(self):
        from app.core.timezone import KST, today_kst
        from app.mcp_server.tooling.market_data_indicators import _cache_first_kr

        today = today_kst()
        prev = today - timedelta(days=1)
        after_hours = datetime.combine(today, datetime.min.time(), tzinfo=KST).replace(
            hour=20, minute=28
        )
        kis_frame = self._frame([prev, today])
        upsert_mock = AsyncMock(return_value=1)

        with (
            patch(
                "app.services.daily_candles.repository.DailyCandlesRepository.fetch_recent",
                new=AsyncMock(return_value=[]),
            ),
            patch(
                "app.services.daily_candles.kis_daily_fetcher.fetch_kr_daily_unclamped",
                new=AsyncMock(return_value=kis_frame),
            ),
            patch(
                "app.services.daily_candles.repository.DailyCandlesRepository.upsert_rows",
                new=upsert_mock,
            ),
        ):
            df = await _cache_first_kr(symbol="005930", count=2, now=after_hours)

        # Only the settled bar reaches the repository — the sole writer of
        # kr_candles_1d and of its revision log, so no revision row exists.
        upsert_mock.assert_awaited_once()
        persisted = upsert_mock.call_args.kwargs["rows"]
        assert [r.time_utc.astimezone(KST).date() for r in persisted] == [prev]
        # The caller still sees the live frame, today's bar included.
        assert len(df) == 2

    @pytest.mark.asyncio
    async def test_next_day_run_writes_the_settled_bar(self):
        from app.core.timezone import KST, today_kst
        from app.mcp_server.tooling.market_data_indicators import _cache_first_kr

        today = today_kst()
        yesterday = today - timedelta(days=1)
        next_morning = datetime.combine(today, datetime.min.time(), tzinfo=KST).replace(
            hour=7, minute=10
        )
        kis_frame = self._frame([yesterday - timedelta(days=1), yesterday])
        upsert_mock = AsyncMock(return_value=2)

        with (
            patch(
                "app.services.daily_candles.repository.DailyCandlesRepository.fetch_recent",
                new=AsyncMock(return_value=[]),
            ),
            patch(
                "app.services.daily_candles.kis_daily_fetcher.fetch_kr_daily_unclamped",
                new=AsyncMock(return_value=kis_frame),
            ),
            patch(
                "app.services.daily_candles.repository.DailyCandlesRepository.upsert_rows",
                new=upsert_mock,
            ),
        ):
            await _cache_first_kr(symbol="005930", count=2, now=next_morning)

        persisted = upsert_mock.call_args.kwargs["rows"]
        assert sorted(r.time_utc.astimezone(KST).date() for r in persisted) == [
            yesterday - timedelta(days=1),
            yesterday,
        ]

    @pytest.mark.asyncio
    async def test_after_close_cached_previous_session_skips_the_live_fetch(self):
        """hk 7647: after the KRX close the newest storable bar is the previous
        session, so a DB covering it is served and KIS is never called — the
        write rule must not turn every read into an uncacheable live fetch."""
        import exchange_calendars as xcals

        from app.core.timezone import KST
        from app.mcp_server.tooling.market_data_indicators import _cache_first_kr

        cal = xcals.get_calendar("XKRX")
        today = datetime.now(KST).date()
        latest = pd.Timestamp(
            cal.date_to_session(pd.Timestamp(today), direction="previous")
        ).date()
        prev = pd.Timestamp(cal.previous_session(pd.Timestamp(latest))).date()
        after_close = datetime.combine(latest, datetime.min.time(), tzinfo=KST).replace(
            hour=16, minute=5
        )
        newest = datetime.combine(prev, datetime.min.time(), tzinfo=UTC).replace(
            hour=6, minute=31
        )
        cached_rows = [
            _make_row("005930", "KRX", newest - timedelta(days=i), 70000.0 + i)
            for i in range(5)
        ]

        with (
            patch(
                "app.services.daily_candles.repository.DailyCandlesRepository.fetch_recent",
                new=AsyncMock(return_value=list(reversed(cached_rows))),
            ),
            patch(
                "app.services.daily_candles.kis_daily_fetcher.fetch_kr_daily_unclamped",
                new=AsyncMock(),
            ) as mock_kis,
        ):
            df = await _cache_first_kr(symbol="005930", count=5, now=after_close)

        mock_kis.assert_not_awaited()
        assert len(df) == 5


@pytest.mark.asyncio
async def test_short_equity_cache_can_use_matching_stored_indicators():
    from app.mcp_server.tooling import market_data_indicators as indicators
    from app.services.daily_indicators import project_indicators

    newest = datetime(2026, 12, 10, 12, tzinfo=UTC)
    rows = [
        _make_row("005930", "KRX", newest - timedelta(days=49 - i), 100 + (i % 7))
        for i in range(50)
    ]
    projected = project_indicators(
        [{"close": row.close, "high": row.high, "low": row.low} for row in rows]
    )
    with (
        patch(
            "app.services.daily_candles.repository.DailyCandlesRepository.fetch_recent",
            new=AsyncMock(return_value=rows),
        ),
        patch(
            "app.services.daily_candles.kis_daily_fetcher.fetch_kr_daily_unclamped",
            new=AsyncMock(side_effect=RuntimeError("provider unavailable")),
        ),
        patch.object(
            indicators,
            "read_daily_indicators",
            new=AsyncMock(return_value=[projected | {"venue": "KRX"}]),
        ) as read,
    ):
        frame = await indicators._fetch_ohlcv_for_indicators("005930", "equity_kr")
        stored = await indicators._stored_equity_indicators(
            frame, "005930", ["rsi", "atr"]
        )

    assert stored == indicators._compute_indicators(frame, ["rsi", "atr"])
    assert read.await_args.args[1:4] == ("kr", ["005930"], newest.date())
