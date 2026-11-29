"""CLI contract for the KRX short-selling collector (hk 7302)."""

from __future__ import annotations

from datetime import date

import pytest

from scripts import collect_krx_short_daily as cli

pytestmark = pytest.mark.unit


def test_a_single_date_defaults_to_a_dry_run_for_both_markets() -> None:
    args = cli.parse_args(["--date", "2026-11-25"])
    assert args.dry_run is True
    assert args.from_date == args.to_date == date(2026, 11, 25)
    assert args.markets == ("kospi", "kosdaq")


def test_commit_turns_off_the_dry_run() -> None:
    args = cli.parse_args(["--date", "2026-11-25", "--commit"])
    assert args.dry_run is False


def test_a_range_needs_both_ends_and_must_not_be_inverted() -> None:
    with pytest.raises(SystemExit):
        cli.parse_args(["--from-date", "2026-11-25"])
    with pytest.raises(SystemExit):
        cli.parse_args(["--from-date", "2026-11-26", "--to-date", "2026-11-25"])


def test_the_minimum_interval_has_a_floor() -> None:
    with pytest.raises(SystemExit):
        cli.parse_args(["--date", "2026-11-25", "--min-interval-seconds", "0.5"])


def test_weekend_dates_are_never_requested() -> None:
    days = cli.session_dates(date(2026, 11, 27), date(2026, 11, 30))  # Fri..Mon
    assert days == [date(2026, 11, 27), date(2026, 11, 30)]


def test_combined_exit_codes() -> None:
    assert cli._combined_exit([0, 0], single_day=False) == 0
    assert cli._combined_exit([4], single_day=True) == 4
    assert cli._combined_exit([4, 0], single_day=False) == 0
    assert cli._combined_exit([0, 1], single_day=False) == 1
    assert cli._combined_exit([4], single_day=False) == 0


@pytest.mark.asyncio
async def test_the_throttle_waits_between_consecutive_requests() -> None:
    waits: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        waits.append(seconds)

    class Inner:
        async def fetch_day(self, market: str, session_date: date) -> dict:
            return {"market": market}

    throttled = cli.ThrottledClient(Inner(), min_interval=2.0, sleep=fake_sleep)
    await throttled.fetch_day("kospi", date(2026, 11, 25))
    await throttled.fetch_day("kosdaq", date(2026, 11, 25))

    assert len(waits) == 1
    assert 0 < waits[0] <= 2.0
