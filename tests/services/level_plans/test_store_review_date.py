"""hk 8076: the stored next_review_date column is a date, the candidate is ISO text."""

from datetime import date

from app.services.level_plans.store import review_date


def test_iso_text_becomes_a_date() -> None:
    assert review_date("2026-12-09") == date(2026, 12, 9)


def test_absent_review_date_stays_none() -> None:
    assert review_date(None) is None
