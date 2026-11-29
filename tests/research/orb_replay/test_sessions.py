"""XNYS session dates for the two fixed periods (local calendar data, no network)."""

from __future__ import annotations

from datetime import date

import pytest

from research.orb_replay.sessions import PERIODS, xnys_sessions


def test_periods_are_the_contract_dates() -> None:
    assert PERIODS["tuning"] == (date(2026, 6, 1), date(2026, 9, 30))
    assert PERIODS["validation"] == (date(2026, 10, 1), date(2026, 11, 27))


def test_full_holidays_are_skipped() -> None:
    sessions = xnys_sessions(date(2026, 7, 1), date(2026, 7, 6))

    # 2026-07-03 is the observed Independence Day holiday.
    assert sessions == [date(2026, 7, 1), date(2026, 7, 2), date(2026, 7, 6)]


def test_thanksgiving_is_skipped_and_the_early_close_day_is_kept() -> None:
    sessions = xnys_sessions(date(2026, 11, 25), date(2026, 11, 30))

    assert date(2026, 11, 26) not in sessions  # Thanksgiving
    # Early close at 13:00 ET; the 09:30-10:00 window is unaffected.
    assert date(2026, 11, 27) in sessions


def test_period_session_counts() -> None:
    tuning_start, tuning_end = PERIODS["tuning"]
    validation_start, validation_end = PERIODS["validation"]

    assert len(xnys_sessions(tuning_start, tuning_end)) == 85
    assert len(xnys_sessions(validation_start, validation_end)) == 41


def test_sessions_are_ascending_and_unique() -> None:
    sessions = xnys_sessions(date(2026, 6, 1), date(2026, 9, 30))

    assert sessions == sorted(set(sessions))


def test_reversed_range_is_refused() -> None:
    with pytest.raises(ValueError):
        xnys_sessions(date(2026, 6, 2), date(2026, 6, 1))


def test_requested_calendar_range_extends_beyond_default_calendar_end() -> None:
    sessions = xnys_sessions(date(2030, 1, 2), date(2030, 1, 2))

    assert sessions == [date(2030, 1, 2)]
