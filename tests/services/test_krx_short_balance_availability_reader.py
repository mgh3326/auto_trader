"""Availability rule and the reader's visibility filter (hk 7347)."""

from __future__ import annotations

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy.dialects import postgresql

from app.services.krx_short_balance.availability import (
    AVAILABLE_AT_BASIS,
    CachedAvailability,
    available_at_for,
    xkrx_available_at,
)
from app.services.krx_short_balance.reader import visible_balance_statement

pytestmark = pytest.mark.unit

KST = ZoneInfo("Asia/Seoul")


def _chain(successors: dict[date, date]):
    return lambda day: successors.get(day)


def test_basis_is_the_provisional_rule_name() -> None:
    assert AVAILABLE_AT_BASIS == "inferred_t_plus_2_sessions"


def test_available_at_is_0900_kst_on_the_second_following_session() -> None:
    t, s1, s2 = date(2026, 11, 25), date(2026, 11, 26), date(2026, 11, 27)

    result = available_at_for(t, _chain({t: s1, s1: s2}))

    assert result == datetime(2026, 11, 27, 9, 0, tzinfo=KST)


def test_unconfirmed_first_or_second_session_yields_no_availability() -> None:
    t, s1 = date(2026, 11, 25), date(2026, 11, 26)

    assert available_at_for(t, _chain({})) is None
    assert available_at_for(t, _chain({t: s1})) is None


def test_real_xkrx_calendar_second_session_after_2024_01_02() -> None:
    # 2024-01-03 and 2024-01-04 are ordinary XKRX sessions after the first 2024 session.
    assert xkrx_available_at(date(2024, 1, 2)) == datetime(2024, 1, 4, 9, 0, tzinfo=KST)


def test_cached_availability_resolves_each_trade_date_once() -> None:
    calls: list[date] = []

    def resolve(day: date):
        calls.append(day)
        return datetime(2030, 1, 1, tzinfo=KST)

    cached = CachedAvailability(resolve)
    cached(date(2024, 1, 2))
    cached(date(2024, 1, 2))
    cached(date(2024, 1, 3))

    assert calls == [date(2024, 1, 2), date(2024, 1, 3)]


def test_reader_statement_filters_available_at_against_decision_time() -> None:
    decision = datetime(2026, 11, 26, 10, 0, tzinfo=KST)

    compiled = visible_balance_statement("095570", decision).compile(
        dialect=postgresql.dialect()
    )
    sql = str(compiled)

    assert "available_at <=" in sql
    assert "ORDER BY" in sql and "LIMIT" in sql
    assert decision in compiled.params.values()
    assert "095570" in compiled.params.values()


def test_reader_refuses_a_naive_decision_time() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        visible_balance_statement("095570", datetime(2026, 11, 26, 10, 0))


def test_reader_compares_the_instant_not_the_offset_spelling() -> None:
    utc_instant = datetime(2026, 11, 26, 1, 0, tzinfo=UTC)

    compiled = visible_balance_statement("095570", utc_instant).compile(
        dialect=postgresql.dialect()
    )

    assert utc_instant in compiled.params.values()
