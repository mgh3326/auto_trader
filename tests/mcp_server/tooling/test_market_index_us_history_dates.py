from __future__ import annotations

import datetime

import pandas as pd
import pytest

import app.core.timezone as timezone
import app.mcp_server.tooling.fundamentals_sources_indices as indices

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@pytest.mark.parametrize(
    ("utc_now", "expected_start", "expected_end"),
    [
        (
            datetime.datetime(2026, 12, 8, 0, 30, tzinfo=datetime.UTC),
            datetime.date(2026, 12, 4),
            datetime.date(2026, 12, 8),
        ),
        (
            datetime.datetime(2026, 12, 8, 15, 0, tzinfo=datetime.UTC),
            datetime.date(2026, 12, 5),
            datetime.date(2026, 12, 9),
        ),
    ],
)
async def test_us_history_ends_after_new_york_day(
    monkeypatch, utc_now, expected_start, expected_end
):
    class FrozenDateTime(datetime.datetime):
        @classmethod
        def now(cls, tz=None):
            return (
                utc_now.astimezone(tz)
                if tz is not None
                else utc_now.replace(tzinfo=None)
            )

    monkeypatch.setattr(timezone, "datetime", FrozenDateTime)
    captured = {}

    def download(*args, **kwargs):
        captured.update(kwargs)
        return pd.DataFrame(
            {
                "Open": [10.0, 11.0],
                "High": [10.5, 11.5],
                "Low": [9.5, 10.5],
                "Close": [10.0, 11.0],
                "Volume": [100, 200],
            },
            index=pd.to_datetime(["2026-12-04", "2026-12-07"]),
        )

    class FakeTicker:
        fast_info = {}

    monkeypatch.setattr(indices.yf, "Ticker", lambda *args, **kwargs: FakeTicker())
    monkeypatch.setattr(indices.yf, "download", download)

    if utc_now.hour == 0:
        result = await indices._fetch_index_us_current("^GSPC", "S&P 500", "SPX")
        assert result["change"] == pytest.approx(1.0)
        assert result["change_pct"] == pytest.approx(10.0)
    else:
        await indices._fetch_index_us_history("^GSPC", 2, "day")

    assert captured["start"] == expected_start
    assert captured["end"] == expected_end
