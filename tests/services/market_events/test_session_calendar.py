"""Unit tests for the fail-closed XNYS/XKRX session calendar (ROB-371)."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from app.services.market_events.session_calendar import (
    is_trading_session,
    next_trading_session,
    previous_trading_session,
    regular_session_bounds,
    trading_session_status,
    trading_sessions_in_range,
)


@pytest.mark.unit
def test_weekend_is_not_a_session():
    assert is_trading_session("us", date(2026, 5, 9)) is False  # Saturday
    assert is_trading_session("us", date(2026, 5, 10)) is False  # Sunday


@pytest.mark.unit
def test_us_holiday_is_not_a_session():
    # 2025-07-04 Independence Day — XNYS closed.
    assert is_trading_session("us", date(2025, 7, 4)) is False
    # 2025-12-25 Christmas — XNYS closed.
    assert is_trading_session("us", date(2025, 12, 25)) is False


@pytest.mark.unit
def test_us_regular_weekday_is_a_session():
    assert is_trading_session("us", date(2025, 7, 7)) is True  # Monday, open


@pytest.mark.unit
def test_kr_holiday_is_not_a_session():
    # 2025-01-01 New Year — XKRX closed.
    assert is_trading_session("kr", date(2025, 1, 1)) is False


@pytest.mark.unit
def test_kr_closed_date_overrides_preserve_adjacent_sessions():
    for closed in (date(2026, 6, 3), date(2026, 7, 17)):
        assert trading_session_status("kr", closed) == "closed"
        assert is_trading_session("kr", closed) is False

    for opened in (
        date(2026, 6, 2),
        date(2026, 6, 4),
        date(2026, 7, 16),
        date(2026, 7, 20),
    ):
        assert trading_session_status("kr", opened) == "open"

    assert next_trading_session("kr", date(2026, 6, 2)) == date(2026, 6, 4)
    assert regular_session_bounds("kr", date(2026, 7, 17)) is None
    assert date(2026, 6, 3) not in trading_sessions_in_range(
        "kr", date(2026, 6, 2), date(2026, 6, 4)
    )


@pytest.mark.unit
def test_session_status_distinguishes_closed_from_unknown():
    assert trading_session_status("kr", date(2025, 1, 1)) == "closed"
    assert trading_session_status("kr", date(2025, 1, 2)) == "open"
    assert trading_session_status("kr", date(2100, 1, 4)) == "unknown"


@pytest.mark.unit
def test_far_future_date_fails_closed():
    # Beyond the calendar's precomputed range -> not a session, never an error.
    assert is_trading_session("us", date(2100, 1, 4)) is False


@pytest.mark.unit
def test_far_past_date_fails_closed():
    # Before the calendar's range -> not a session, never an error.
    assert is_trading_session("us", date(1900, 1, 2)) is False


@pytest.mark.unit
def test_next_and_previous_skip_holiday_and_weekend():
    # Thu 2025-07-03 session; Fri 2025-07-04 holiday; next session Mon 2025-07-07.
    assert next_trading_session("us", date(2025, 7, 3)) == date(2025, 7, 7)
    assert previous_trading_session("us", date(2025, 7, 7)) == date(2025, 7, 3)


@pytest.mark.unit
def test_next_trading_session_unresolvable_returns_none():
    assert next_trading_session("us", date(2100, 1, 1)) is None
    assert previous_trading_session("us", date(1900, 1, 1)) is None


@pytest.mark.unit
def test_trading_sessions_in_range_excludes_weekends_holidays():
    sessions = trading_sessions_in_range("us", date(2025, 7, 1), date(2025, 7, 8))
    # Jul 1,2,3 (Tue-Thu sessions), 4 holiday, 5-6 weekend, 7,8 (Mon-Tue sessions).
    assert date(2025, 7, 4) not in sessions
    assert date(2025, 7, 5) not in sessions
    assert date(2025, 7, 3) in sessions
    assert date(2025, 7, 7) in sessions


@pytest.mark.unit
def test_trading_sessions_in_range_out_of_bounds_is_empty():
    assert trading_sessions_in_range("us", date(2100, 1, 1), date(2100, 1, 10)) == []


@pytest.mark.unit
def test_trading_sessions_in_range_reversed_is_empty():
    assert trading_sessions_in_range("us", date(2025, 7, 8), date(2025, 7, 1)) == []


@pytest.mark.unit
def test_regular_session_bounds_us_returns_utc_open_close():
    bounds = regular_session_bounds("us", date(2026, 5, 29))
    assert bounds is not None
    open_utc, close_utc = bounds
    # XNYS regular 09:30-16:00 ET == 13:30-20:00 UTC on this date.
    assert open_utc == datetime(2026, 5, 29, 13, 30, tzinfo=UTC)
    assert close_utc == datetime(2026, 5, 29, 20, 0, tzinfo=UTC)


@pytest.mark.unit
def test_regular_session_bounds_honors_half_day_early_close():
    # Day after US Thanksgiving closes early at 13:00 ET == 18:00 UTC.
    bounds = regular_session_bounds("us", date(2025, 11, 28))
    assert bounds is not None
    _, close_utc = bounds
    assert close_utc == datetime(2025, 11, 28, 18, 0, tzinfo=UTC)


@pytest.mark.unit
def test_regular_session_bounds_kr():
    bounds = regular_session_bounds("kr", date(2026, 5, 29))
    assert bounds is not None
    open_utc, close_utc = bounds
    # XKRX 09:00-15:30 KST == 00:00-06:30 UTC.
    assert open_utc == datetime(2026, 5, 29, 0, 0, tzinfo=UTC)
    assert close_utc == datetime(2026, 5, 29, 6, 30, tzinfo=UTC)


@pytest.mark.unit
def test_regular_session_bounds_weekend_and_holiday_are_none():
    assert regular_session_bounds("us", date(2026, 5, 30)) is None  # Saturday
    assert regular_session_bounds("us", date(2026, 5, 25)) is None  # Memorial Day


@pytest.mark.unit
def test_regular_session_bounds_out_of_range_fails_closed():
    assert regular_session_bounds("us", date(2100, 1, 4)) is None


@pytest.mark.unit
def test_regular_session_bounds_unexpected_error_fails_closed(monkeypatch):
    import app.services.market_events.session_calendar as sc

    def _boom(_market):
        raise RuntimeError("calendar load blew up")

    monkeypatch.setattr(sc, "_calendar", _boom)
    assert sc.regular_session_bounds("us", date(2026, 5, 29)) is None


@pytest.mark.unit
def test_unexpected_calendar_error_fails_closed(monkeypatch):
    # The fail-closed contract must hold for ANY calendar/library error, not
    # just ValueError/KeyError — including the get_calendar() load path.
    import app.services.market_events.session_calendar as sc

    def _boom(_market):
        raise RuntimeError("calendar load blew up")

    monkeypatch.setattr(sc, "_calendar", _boom)
    assert sc.is_trading_session("us", date(2025, 7, 7)) is False
    assert sc.trading_sessions_in_range("us", date(2025, 7, 1), date(2025, 7, 8)) == []
