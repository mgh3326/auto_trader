from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

from app.services.research_candles.session_segment import session_segment_of
from research.minute_store.segments import us_segments

# early close (day after Thanksgiving), DST start/end, holiday, weekend, normal day
DAYS = [
    date(2025, 11, 28),
    date(2024, 3, 11),
    date(2024, 11, 4),
    date(2024, 12, 25),
    date(2024, 3, 9),
    date(2024, 6, 14),
]


def _grid(day: date) -> list[datetime]:
    start = datetime(day.year, day.month, day.day, 3, 0, tzinfo=UTC)
    return [start + timedelta(minutes=15 * i) for i in range(0, 24 * 4)]


def test_vectorised_labels_equal_the_scalar_session_function() -> None:
    times = [t for day in DAYS for t in _grid(day)]
    expected = [session_segment_of("us", "NASD", t) for t in times]
    assert us_segments(times) == expected
    assert {"US_PRE", "US_REGULAR", "US_POST", "UNKNOWN"} <= set(expected)


def test_empty_input() -> None:
    assert us_segments([]) == []
