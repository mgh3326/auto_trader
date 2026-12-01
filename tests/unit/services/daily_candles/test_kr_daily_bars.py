"""hk 7647: the shared settled-bar rule for ``public.kr_candles_1d`` writes."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime

import pytest

from app.core.timezone import KST
from app.services.daily_candles.kr_daily_bars import (
    drop_same_day_kr_rows,
    kr_daily_bar_is_settled,
    kr_daily_bar_kst_date,
    kr_run_date,
)

pytestmark = pytest.mark.unit

# 20:28 KST on 2026-12-01 — the audit's after-hours write for 105,560.
_RUN = datetime(2026, 12, 1, 20, 28, tzinfo=KST)


@dataclass(frozen=True)
class _Row:
    """Row-shaped stub; KIS daily dates arrive as UTC midnight."""

    time_utc: datetime


def _row(day: str) -> _Row:
    return _Row(time_utc=datetime.fromisoformat(f"{day}T00:00:00+00:00"))


def test_kst_date_of_a_utc_midnight_bar_is_the_kst_session_day():
    assert kr_daily_bar_kst_date(_row("2026-12-01").time_utc).isoformat() == (
        "2026-12-01"
    )


def test_naive_bar_timestamps_are_read_as_utc():
    naive = datetime(2026, 11, 30, 15, 0)
    assert kr_daily_bar_kst_date(naive).isoformat() == "2026-12-01"


def test_run_date_uses_the_kst_calendar_day():
    assert kr_run_date(_RUN).isoformat() == "2026-12-01"
    # 00:30 KST is still the same KST day even though UTC says 15:30 the day before.
    assert kr_run_date(datetime(2026, 12, 1, 0, 30, tzinfo=KST)).isoformat() == (
        "2026-12-01"
    )
    assert kr_run_date(datetime(2026, 11, 30, 15, 30, tzinfo=UTC)).isoformat() == (
        "2026-12-01"
    )
    assert kr_run_date(datetime(2026, 12, 1, 7, 10)).isoformat() == "2026-12-01"


def test_only_bars_before_the_run_day_are_settled():
    run_date = kr_run_date(_RUN)
    assert kr_daily_bar_is_settled(_row("2026-11-30").time_utc, run_date=run_date)
    assert not kr_daily_bar_is_settled(_row("2026-12-01").time_utc, run_date=run_date)
    assert not kr_daily_bar_is_settled(_row("2026-12-02").time_utc, run_date=run_date)


def test_the_next_day_makes_the_previous_session_settled():
    rows = [_row("2026-11-28"), _row("2026-12-01")]
    kept, dropped = drop_same_day_kr_rows(
        rows, run_date=kr_run_date(datetime(2026, 12, 2, 7, 10, tzinfo=KST))
    )
    assert [row.time_utc.date().isoformat() for row in kept] == [
        "2026-11-28",
        "2026-12-01",
    ]
    assert dropped == 0


def test_same_day_rows_are_dropped_and_counted():
    rows = [_row("2026-11-27"), _row("2026-11-30"), _row("2026-12-01")]
    kept, dropped = drop_same_day_kr_rows(rows, run_date=kr_run_date(_RUN))
    assert [row.time_utc.date().isoformat() for row in kept] == [
        "2026-11-27",
        "2026-11-30",
    ]
    assert dropped == 1


def test_an_all_same_day_frame_yields_no_rows():
    kept, dropped = drop_same_day_kr_rows(
        [_row("2026-12-01")], run_date=kr_run_date(_RUN)
    )
    assert kept == []
    assert dropped == 1
