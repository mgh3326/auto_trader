"""Synthetic-fixture tests: sessions, gap measurement, release-to-session mapping, events."""

from __future__ import annotations

from datetime import UTC, date, datetime, time

import pytest

from research.us_earnings_gap.constants import ET
from research.us_earnings_gap.events import (
    REASON_TIME_INTRADAY_CODE,
    REASON_TIME_UNKNOWN,
    REASON_TIME_UNPARSEABLE,
    benzinga_events,
    benzinga_known_at,
    classify_et_time,
    sec_events,
)
from research.us_earnings_gap.sessions import (
    SessionAgg,
    build_calendar,
    build_measured,
    close_instants,
    et_instant,
    exit_is_at_close,
    map_release_to_session,
)

THU = date(2024, 6, 6)
FRI = date(2024, 6, 7)
MON = date(2024, 6, 10)
TUE = date(2024, 6, 11)


def agg(
    symbol: str,
    day: date,
    open_price: float,
    exit_price: float,
    last_hhmm: tuple[int, int] = (15, 59),
) -> SessionAgg:
    return SessionAgg(
        symbol=symbol,
        day=day,
        open_price=open_price,
        open_ts=et_instant(day, time(9, 30)),
        exit_price=exit_price,
        last_ts=et_instant(day, time(*last_hhmm)),
    )


CALENDAR = [THU, FRI, MON, TUE]


def close_map() -> dict[date, datetime]:
    return {day: et_instant(day, time(16, 0)) for day in CALENDAR}


# --- calendar -------------------------------------------------------------


def test_calendar_needs_min_symbols_with_an_open_print():
    aggs = [agg("A", THU, 10, 10), agg("B", THU, 10, 10), agg("A", FRI, 10, 10)]
    assert build_calendar(aggs, min_symbols=2) == [THU]
    assert build_calendar(aggs, min_symbols=1) == [THU, FRI]


def test_close_is_measured_from_the_latest_last_bar_so_half_days_work():
    half_day = agg("A", THU, 10, 10, last_hhmm=(12, 59))
    full = agg("B", THU, 10, 10, last_hhmm=(15, 59))
    closes = close_instants([half_day, full])
    assert closes[THU] == et_instant(THU, time(16, 0))  # from the full-day symbol
    # The half-day bar only counts as the close when it is within tolerance of the day's close.
    assert exit_is_at_close(half_day, closes[THU]) is False
    assert exit_is_at_close(full, closes[THU]) is True


# --- measured gaps --------------------------------------------------------


def test_gap_is_open_over_prior_exit_and_return_is_sign_adjusted():
    aggs = {
        ("A", THU): agg("A", THU, 100.0, 100.0),
        ("A", FRI): agg("A", FRI, 105.0, 110.0),  # gap +5%, continues to 110
        ("B", THU): agg("B", THU, 50.0, 50.0),
        ("B", FRI): agg("B", FRI, 47.5, 45.0),  # gap -5%, continues down to 45
    }
    measured = build_measured(aggs, [THU, FRI], close_map())
    up = measured[("A", FRI)]
    down = measured[("B", FRI)]
    assert up.gap == pytest.approx(0.05)
    assert up.side == 1
    assert up.raw_return == pytest.approx(110 / 105 - 1)
    assert up.gap_held is True
    assert down.gap == pytest.approx(-0.05)
    assert down.side == -1
    assert down.raw_return == pytest.approx(-(45 / 47.5 - 1))
    assert down.gap_held is True


def test_gap_not_held_when_close_gives_back_the_prior_close():
    aggs = {
        ("A", THU): agg("A", THU, 100.0, 100.0),
        ("A", FRI): agg("A", FRI, 105.0, 99.0),  # closes below prior close
    }
    measured = build_measured(aggs, [THU, FRI], close_map())
    assert measured[("A", FRI)].gap_held is False


def test_unmeasured_symbol_sessions_are_absent_not_zero():
    aggs = {
        ("A", THU): agg("A", THU, 100.0, 100.0),
        ("A", FRI): SessionAgg(
            "A", FRI, None, None, 101.0, et_instant(FRI, time(15, 59))
        ),
        ("B", THU): agg("B", THU, 10.0, 10.0),
        ("B", FRI): agg("B", FRI, 10.5, 10.5, last_hhmm=(15, 40)),  # last bar too early
    }
    measured = build_measured(aggs, [THU, FRI], close_map())
    assert ("A", FRI) not in measured  # no 09:30 print
    assert ("B", FRI) not in measured  # exit bar not at the close


def test_missing_previous_session_leaves_the_day_unmeasured():
    aggs = {("A", FRI): agg("A", FRI, 105.0, 110.0)}
    assert build_measured(aggs, [THU, FRI], close_map()) == {}


# --- release to session mapping -----------------------------------------


def test_premarket_release_maps_to_the_same_day_open():
    known = et_instant(FRI, time(7, 0))
    assert map_release_to_session(known, CALENDAR, close_map()) == (FRI, None)


def test_after_close_release_maps_to_the_next_session():
    known = et_instant(FRI, time(16, 5))
    assert map_release_to_session(known, CALENDAR, close_map()) == (MON, None)


def test_weekend_release_maps_to_the_monday_session():
    known = et_instant(date(2024, 6, 8), time(10, 0))  # Saturday
    assert map_release_to_session(known, CALENDAR, close_map()) == (MON, None)


def test_release_during_regular_hours_is_intraday_not_an_opening_gap():
    known = et_instant(FRI, time(10, 0))
    assert map_release_to_session(known, CALENDAR, close_map()) == (
        None,
        "intraday_release",
    )


def test_release_before_the_first_calendar_session_is_refused():
    known = et_instant(date(2024, 6, 1), time(10, 0))
    assert map_release_to_session(known, CALENDAR, close_map()) == (
        None,
        "before_first_session",
    )


def test_release_after_the_last_calendar_session_is_refused():
    known = et_instant(date(2024, 6, 20), time(10, 0))
    assert map_release_to_session(known, CALENDAR, close_map()) == (
        None,
        "after_last_session",
    )


# --- events ---------------------------------------------------------------


def test_benzinga_clock_time_is_read_as_eastern():
    known, reason = benzinga_known_at(FRI, "16:00:00")
    assert reason is None
    assert known.astimezone(ET).time() == time(16, 0)
    assert known.astimezone(ET).date() == FRI


def test_benzinga_legacy_codes_and_unknowns():
    assert benzinga_known_at(FRI, "bmo")[0].astimezone(ET).time() == time(7, 0)
    assert benzinga_known_at(FRI, "amc")[0].astimezone(ET).time() == time(16, 5)
    assert benzinga_known_at(FRI, "dmh") == (None, REASON_TIME_INTRADAY_CODE)
    assert benzinga_known_at(FRI, "") == (None, REASON_TIME_UNKNOWN)
    assert benzinga_known_at(FRI, None) == (None, REASON_TIME_UNKNOWN)
    assert benzinga_known_at(FRI, "25:99") == (None, REASON_TIME_UNPARSEABLE)


def test_classify_uses_the_et_clock_of_the_known_instant():
    assert classify_et_time(et_instant(FRI, time(8, 0))) == "premarket"
    assert classify_et_time(et_instant(FRI, time(12, 0))) == "intraday"
    assert classify_et_time(et_instant(FRI, time(16, 30))) == "after_close"


def _snap(fetched: str, rows: list[dict]) -> dict:
    return {"fetched_at": fetched, "rows": rows}


def test_benzinga_keeps_first_seen_and_counts_time_revisions():
    row = {"id": "e1", "ticker": "AAPL", "date": "2024-06-07", "time": "16:00:00"}
    later = {**row, "time": "16:30:00"}
    doc = {
        "snapshots": [
            _snap("2024-06-01T12:00:00Z", [row]),
            _snap("2024-06-03T12:00:00Z", [later]),
        ]
    }
    (event,) = benzinga_events(doc)
    assert event.symbol == "AAPL"
    assert event.first_seen_at == datetime(2024, 6, 1, 12, 0, tzinfo=UTC)
    assert event.revisions == 1
    assert event.known_at.astimezone(ET).time() == time(16, 30)


def test_benzinga_universe_filter_and_db_symbol_normalisation():
    doc = {
        "snapshots": [
            _snap(
                "2024-06-01T12:00:00Z",
                [
                    {
                        "id": "1",
                        "ticker": "BRK.B",
                        "date": "2024-06-07",
                        "time": "16:00:00",
                    },
                    {
                        "id": "2",
                        "ticker": "MSFT",
                        "date": "2024-06-07",
                        "time": "16:00:00",
                    },
                ],
            )
        ]
    }
    events = benzinga_events(doc, universe={"BRK.B"})
    assert [e.symbol for e in events] == ["BRK.B"]


def test_sec_items_and_acceptance_are_read_as_utc():
    doc = {
        "filings": [
            {
                "ticker": "NVDA",
                "form": "8-K",
                "items": "2.02,9.01",
                "accessionNumber": "0001",
                "acceptanceDateTime": "2024-06-07T20:05:00.000Z",
            },
            {
                "ticker": "NVDA",
                "form": "8-K",
                "items": "5.02",
                "accessionNumber": "0002",
                "acceptanceDateTime": "2024-06-08T20:05:00.000Z",
            },
            {
                "ticker": "NVDA",
                "form": "10-Q",
                "items": "2.02",
                "accessionNumber": "0003",
                "acceptanceDateTime": "2024-06-08T20:05:00.000Z",
            },
            {
                "ticker": "NVDA",
                "form": "8-K",
                "items": "2.02",
                "accessionNumber": "0004",
                "acceptanceDateTime": "not a time",
            },
        ]
    }
    events = sec_events(doc)
    assert [e.provider_id for e in events] == ["0001", "0004"]
    good, bad = events
    assert good.known_at == datetime(2024, 6, 7, 20, 5, tzinfo=UTC)
    assert good.event_date == FRI
    assert good.time_class == "after_close"
    assert bad.known_at is None and bad.reason == "acceptance_unparseable"


def test_release_inside_the_last_calendar_session_is_intraday():
    known = et_instant(TUE, time(10, 0))  # TUE is the last session in CALENDAR
    assert map_release_to_session(known, CALENDAR, close_map()) == (
        None,
        "intraday_release",
    )


def test_release_after_the_last_session_close_is_after_last_session():
    known = et_instant(TUE, time(16, 5))
    assert map_release_to_session(known, CALENDAR, close_map()) == (
        None,
        "after_last_session",
    )


def test_previous_session_without_a_0930_print_is_not_measured():
    """A measured gap needs the prior session's 09:30 print as well as its close."""
    aggs = {
        ("A", THU): SessionAgg(
            "A", THU, None, None, 100.0, et_instant(THU, time(15, 59))
        ),
        ("A", FRI): agg("A", FRI, 105.0, 110.0),
    }
    assert ("A", FRI) not in build_measured(aggs, [THU, FRI], close_map())
