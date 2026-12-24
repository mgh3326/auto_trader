"""hk 7912: the intraday_move provisional factor and its point-in-time reads."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import ProgrammingError

from app.services.candidate_scoring import provisional
from app.services.candidate_scoring.policy import load_policy
from app.services.candidate_scoring.price_factors import Bar
from app.services.candidate_scoring.ranking import Candidate, Observation
from app.services.candidate_scoring.runs import build_payload
from app.services.market_events.session_calendar import regular_session_bounds

KST = provisional.KST
DAY = date(2026, 11, 30)  # Monday: KR and US trading sessions
PREVIOUS = date(2026, 11, 27)
FIRST_SESSION = date(2026, 11, 25)  # the earliest eligible session in the fixtures
KR_CUTOFF = datetime(2026, 11, 30, 5, tzinfo=UTC)  # 14:00 KST, KRX regular
US_CUTOFF = datetime(2026, 11, 30, 16, tzinfo=UTC)  # 11:00 ET, US regular
CRYPTO_CUTOFF = datetime(2026, 11, 30, 18, tzinfo=UTC)
PRICE_FACTORS = ("momentum", "distance_to_support", "rsi", "volatility", "turnover")


def kst(hour: int, minute: int = 0, day: date = DAY) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=KST)


def kr_daily(close: str, day: date = PREVIOUS) -> Bar:
    """A settled KRX daily bar: 20:00 KST settlement, written five minutes later."""
    settled = kst(20, 0, day)
    return Bar(
        Decimal(close),
        Decimal(close),
        None,
        settled,
        settled + timedelta(minutes=5),
        "fixture",
    )


def us_daily(close: str, day: date = PREVIOUS) -> Bar:
    bounds = regular_session_bounds("us", day)
    assert bounds is not None
    settled = bounds[1]
    return Bar(
        Decimal(close),
        Decimal(close),
        None,
        settled,
        settled + timedelta(minutes=5),
        "fixture",
    )


def crypto_daily(close: str, day: date) -> Bar:
    """A completed UTC daily bar: it closes at the next UTC midnight."""
    settled = datetime(day.year, day.month, day.day, tzinfo=UTC) + timedelta(days=1)
    return Bar(
        Decimal(close),
        Decimal(close),
        None,
        settled,
        settled + timedelta(minutes=1),
        "fixture",
    )


def minute(
    symbol: str,
    start: datetime,
    close: str,
    *,
    volume: str = "100",
    received: datetime | None = None,
    venue: str = "KRX",
    **revised,
) -> dict:
    row = {
        "symbol": symbol,
        "start": start,
        "venue": venue,
        "close": Decimal(close),
        "volume": Decimal(volume),
        "retrieved_at": received or start + timedelta(seconds=80),
        "revised_close": None,
        "revised_volume": None,
        "revised_at": None,
    }
    row.update(revised)
    return row


class _Rows:
    def __init__(self, rows):
        self.rows = rows

    def mappings(self):
        return SimpleNamespace(all=lambda: list(self.rows))


class _Scalar:
    def __init__(self, value):
        self.value = value

    def scalar(self):
        return self.value


class _Nested:
    async def __aenter__(self):
        return None

    async def __aexit__(self, *exception):
        return False


class FakeDb:
    """Answers the intraday rows by statement shape."""

    def __init__(
        self,
        *,
        first=None,
        minutes=(),
        official=(),
        trade=(),
        listing=(),
        error=None,
    ):
        self.first = first
        self.minutes = list(minutes)
        self.official = list(official)
        self.trade = list(trade)
        self.listing = list(listing)
        self.error = error
        self.calls: list[tuple[str, dict | None]] = []

    def begin_nested(self):
        return _Nested()

    async def execute(self, statement, params=None):
        self.calls.append((str(statement), params))
        if self.error is not None:
            raise self.error
        sql = str(statement)
        if "krx_official_daily" in sql:
            return _Rows(self.official)
        if "us_symbol_universe" in sql:
            return _Rows(self.listing)
        if "DISTINCT" in sql:
            return _Rows(self.trade)
        if any(
            statement is first_query
            for first_query in (
                provisional._FIRST_KR_MINUTE,
                provisional._FIRST_US_MINUTE,
                provisional._FIRST_UPBIT_MINUTE,
            )
        ):
            return _Scalar(self.first)
        return _Rows(self.minutes)


class _AbsentTable(Exception):
    sqlstate = "42P01"


def sql_for(db: FakeDb, needle: str) -> list[dict | None]:
    return [params for sql, params in db.calls if needle in sql]


def minute_params(db: FakeDb, needle: str = "candles_1m AS b") -> list[dict]:
    """Params of the recent-window minute reads (they carry the ``lo`` bound)."""
    return [
        params
        for sql, params in db.calls
        if needle in sql and params is not None and "lo" in params
    ]


# --- policy ---------------------------------------------------------------


def test_policy_declares_intraday_move_at_half_weight_both_ways():
    policy = load_policy()

    assert policy.factor_validation["intraday_move"] == "provisional"
    assert "intraday_move" in policy.provisional_factors
    assert policy.factors["buy"]["intraday_move"].weight == Decimal("0.5")
    assert policy.factors["buy"]["intraday_move"].direction == 1
    assert policy.factors["sell"]["intraday_move"].weight == Decimal("0.5")
    assert policy.factors["sell"]["intraday_move"].direction == -1


def test_binance_has_no_intraday_move_and_reports_not_applicable():
    assert "intraday_move" in provisional.inapplicable_factors("binance")
    assert "intraday_move" not in provisional.inapplicable_factors("kr")
    assert "intraday_move" not in provisional.inapplicable_factors("us")
    assert "intraday_move" not in provisional.inapplicable_factors("upbit")
    payload = build_payload(
        {"buy": [Candidate("BTCUSDT", {})]}, US_CUTOFF, "binance", load_policy()
    )
    row = payload["buy"][0]

    assert row["provisional_factors"]["intraday_move"]["state"] == "unused"
    assert row["provisional_factors"]["intraday_move"]["reason"] == "not_applicable"
    assert payload["factor_validation"]["intraday_move"]["source_state"] == (
        "not_applicable"
    )


def test_first_session_statements_are_ordered_lookups_with_the_same_filters():
    for statement in (provisional._FIRST_KR_MINUTE, provisional._FIRST_US_MINUTE):
        sql = str(statement)

        assert "min(" not in sql.lower()
        assert "ORDER BY b.time" in sql
        assert "LIMIT 1" in sql
        assert "b.retrieved_at < :cutoff" in sql
        assert provisional._NOT_FIRST_RECEIPT in sql


@pytest.mark.asyncio
async def test_first_session_is_kept_for_later_cutoffs_and_not_replaced_by_earlier():
    db = FakeDb(first=date(2026, 11, 25))
    later = KR_CUTOFF + timedelta(hours=1)

    assert await provisional._first_minute_session(db, "kr", KR_CUTOFF) == FIRST_SESSION
    assert await provisional._first_minute_session(db, "kr", later) == FIRST_SESSION
    assert len(db.calls) == 1

    # An earlier cutoff queries again and returns what it finds, but the kept
    # value (found for the later cutoff) stays for the cutoffs after it.
    db.first = date(2026, 11, 20)
    earlier = KR_CUTOFF - timedelta(hours=1)
    assert await provisional._first_minute_session(db, "kr", earlier) == date(
        2026, 11, 20
    )
    assert len(db.calls) == 2
    assert await provisional._first_minute_session(db, "kr", later) == FIRST_SESSION
    assert len(db.calls) == 2


@pytest.mark.asyncio
async def test_a_none_first_session_is_queried_again_and_never_kept():
    db = FakeDb(first=None)

    assert await provisional._first_minute_session(db, "us", US_CUTOFF) is None
    assert await provisional._first_minute_session(db, "us", US_CUTOFF) is None
    assert len(db.calls) == 2

    db.first = date(2026, 11, 25)
    assert await provisional._first_minute_session(db, "us", US_CUTOFF) == FIRST_SESSION
    assert len(db.calls) == 3
    later = US_CUTOFF + timedelta(hours=1)
    assert await provisional._first_minute_session(db, "us", later) == FIRST_SESSION
    assert len(db.calls) == 3


@pytest.mark.asyncio
async def test_the_kept_session_is_per_market_for_kr_us_and_upbit():
    db = FakeDb(first=datetime(2026, 11, 29, tzinfo=UTC))

    assert await provisional._first_minute_session(db, "upbit", CRYPTO_CUTOFF) == (
        date(2026, 11, 29)
    )
    db.first = date(2026, 11, 25)
    assert await provisional._first_minute_session(db, "kr", KR_CUTOFF) == FIRST_SESSION
    assert await provisional._first_minute_session(db, "us", US_CUTOFF) == FIRST_SESSION
    assert len(db.calls) == 3
    assert await provisional._first_minute_session(db, "upbit", CRYPTO_CUTOFF) == (
        date(2026, 11, 29)
    )
    assert len(db.calls) == 3


# --- the move itself ------------------------------------------------------


@pytest.mark.asyncio
async def test_kr_krx_regular_reads_the_last_closed_trade():
    rows = [
        minute("000660", kst(13, 57), "123000"),
        minute("000660", kst(13, 58), "123500"),
    ]
    db = FakeDb(first=kst(9), minutes=rows)
    values = {"000660": {}}

    evidence = await provisional._add_intraday_move(
        db, "kr", KR_CUTOFF, values, {"000660": [kr_daily("120000")]}
    )

    observation = values["000660"]["intraday_move"]
    assert observation.value == (Decimal("123500") / Decimal("120000")) - 1
    assert observation.source == "intraday_move:KRX"
    assert observation.event_at == kst(13, 58)
    assert observation.first_observed_at == kst(13, 58) + timedelta(seconds=80)
    assert observation.unavailable_reason(KR_CUTOFF) is None
    assert evidence["covered_symbols"] == 1
    assert evidence["symbols"]["000660"] == {
        "reason": None,
        "source": "intraday_move:KRX",
    }
    # 14:00 KST is the KRX regular session, so the KRX venue is read.
    assert (
        sql_for(db, "kr_candles_1m AS b AND")
        or sql_for(db, "AS start")[0]["venue"] == "KRX"
    )


@pytest.mark.asyncio
async def test_kr_nxt_pre_reads_the_ntx_venue():
    pre_open = kst(8, 30)
    rows = [minute("000660", kst(8, 28), "121000", venue="NTX")]
    db = FakeDb(first=kst(8), minutes=rows)
    values = {"000660": {}}

    await provisional._add_intraday_move(
        db, "kr", pre_open, values, {"000660": [kr_daily("120000")]}
    )

    observation = values["000660"]["intraday_move"]
    assert observation.source == "intraday_move:NTX"
    assert observation.value == (Decimal("121000") / Decimal("120000")) - 1
    assert minute_params(db, "kr_candles_1m")[0]["venue"] == "NTX"


@pytest.mark.asyncio
async def test_us_regular_prefers_the_listing_exchange():
    rows = [
        minute("AAPL", datetime(2026, 11, 30, 15, 57, tzinfo=UTC), "190", venue="NASD"),
        minute("AAPL", datetime(2026, 11, 30, 15, 58, tzinfo=UTC), "191", venue="NASD"),
        # The day-market family is eligible but ranks after the listing.
        minute(
            "AAPL",
            datetime(2026, 11, 30, 15, 58, tzinfo=UTC),
            "999",
            venue=provisional.TOSS_US_VENUE,
        ),
    ]
    db = FakeDb(minutes=rows, listing=[{"symbol": "AAPL", "exchange": "NASD"}])
    values = {"AAPL": {}}

    await provisional._add_intraday_move(
        db, "us", US_CUTOFF, values, {"AAPL": [us_daily("180")]}
    )

    observation = values["AAPL"]["intraday_move"]
    assert observation.source == "intraday_move:NASD"
    assert observation.value == (Decimal("191") / Decimal("180")) - 1
    assert minute_params(db, "us_candles_1m")[0]["segments"] == [
        "US_DAY",
        "US_REGULAR",
    ]


@pytest.mark.asyncio
async def test_us_unproven_listing_never_falls_back_to_any_exchange():
    # The universe row was last written after the cutoff, so the exchange at
    # the cutoff is unproven; listing-exchange bars must not answer.
    rows = [
        minute("AAPL", datetime(2026, 11, 30, 15, 58, tzinfo=UTC), "191", venue="NASD")
    ]
    db = FakeDb(minutes=rows, listing=[])
    values = {"AAPL": {}}

    evidence = await provisional._add_intraday_move(
        db, "us", US_CUTOFF, values, {"AAPL": [us_daily("180")]}
    )

    assert values["AAPL"] == {}
    assert evidence["symbols"]["AAPL"]["reason"] == "not_collected"
    assert minute_params(db, "us_candles_1m")[0]["segments"] == [
        "US_DAY",
        "US_REGULAR",
    ]


@pytest.mark.asyncio
async def test_us_unproven_listing_still_accepts_a_day_market_row():
    rows = [
        minute(
            "AAPL",
            datetime(2026, 11, 30, 15, 58, tzinfo=UTC),
            "192",
            venue=provisional.TOSS_US_VENUE,
        )
    ]
    db = FakeDb(minutes=rows, listing=[])
    values = {"AAPL": {}}

    await provisional._add_intraday_move(
        db, "us", US_CUTOFF, values, {"AAPL": [us_daily("180")]}
    )

    observation = values["AAPL"]["intraday_move"]
    assert observation.source == "intraday_move:TOSS_INTEGRATED"
    assert observation.value == (Decimal("192") / Decimal("180")) - 1


@pytest.mark.asyncio
async def test_us_day_market_answers_inside_the_premarket_overlap():
    # 04:10 ET is inside the KIS pre-market window while the Toss day market can
    # still be trading (its documented span ends at 04:50 ET).
    cutoff = datetime(2026, 11, 30, 9, 10, tzinfo=UTC)
    rows = [
        minute(
            "AAPL",
            datetime(2026, 11, 30, 9, 8, tzinfo=UTC),
            "205",
            venue=provisional.TOSS_US_VENUE,
        )
    ]
    db = FakeDb(minutes=rows, listing=[{"symbol": "AAPL", "exchange": "NASD"}])
    values = {"AAPL": {}}

    await provisional._add_intraday_move(
        db, "us", cutoff, values, {"AAPL": [us_daily("200")]}
    )

    observation = values["AAPL"]["intraday_move"]
    assert observation.source == "intraday_move:TOSS_INTEGRATED"
    assert minute_params(db, "us_candles_1m")[0]["segments"] == ["US_DAY", "US_PRE"]
    assert provisional.minute_window("us", cutoff).day == date(2026, 11, 30)


def test_a_sunday_evening_cutoff_belongs_to_the_monday_day_market():
    # 21:00 ET Sunday is 06:00 ET Monday by the 20:00 ET rollover; the XNYS
    # check must use that rolled trading day, not the Sunday civil date.
    sunday = datetime(2026, 11, 29, 21, 0, tzinfo=provisional.ET)

    window = provisional.minute_window("us", sunday)

    assert window is not None
    assert window.day == date(2026, 11, 30)
    assert window.segments == frozenset({provisional.US_DAY})


@pytest.mark.asyncio
async def test_upbit_reads_the_24_hour_market():
    rows = [
        minute(
            "KRW-BTC",
            datetime(2026, 11, 30, 17, 57, tzinfo=UTC),
            "100",
            venue="upbit",
        ),
        minute(
            "KRW-BTC",
            datetime(2026, 11, 30, 17, 58, tzinfo=UTC),
            "102",
            venue="upbit",
        ),
    ]
    db = FakeDb(minutes=rows)
    values = {"KRW-BTC": {}}

    await provisional._add_intraday_move(
        db,
        "upbit",
        CRYPTO_CUTOFF,
        values,
        {"KRW-BTC": [crypto_daily("100", date(2026, 11, 29))]},
    )

    observation = values["KRW-BTC"]["intraday_move"]
    observation = values["KRW-BTC"]["intraday_move"]
    assert observation.source == "intraday_move:upbit"
    assert observation.value == Decimal("0.02")


@pytest.mark.asyncio
async def test_upbit_late_write_is_time_unproven_not_stale():
    # The candle exists and is fresh, but its first receipt (the later of page
    # receipt and write) is after the cutoff: that is an unproven time, and the
    # stale probe must not count a row that was not available before the cutoff.
    rows = [
        minute(
            "KRW-BTC",
            datetime(2026, 11, 30, 17, 58, tzinfo=UTC),
            "102",
            venue="upbit",
            received=CRYPTO_CUTOFF + timedelta(seconds=1),
        )
    ]
    db = FakeDb(minutes=rows, trade=[])
    values = {"KRW-BTC": {}}

    evidence = await provisional._add_intraday_move(
        db,
        "upbit",
        CRYPTO_CUTOFF,
        values,
        {"KRW-BTC": [crypto_daily("100", date(2026, 11, 29))]},
    )

    assert values["KRW-BTC"] == {}
    assert evidence["symbols"]["KRW-BTC"]["reason"] == "time_unproven"


@pytest.mark.asyncio
async def test_a_zero_volume_carry_row_is_not_a_trade():
    rows = [
        minute("000660", kst(13, 58), "129000", volume="0"),
        minute("000660", kst(13, 56), "123000"),
    ]
    db = FakeDb(first=kst(9), minutes=rows)
    values = {"000660": {}}

    await provisional._add_intraday_move(
        db, "kr", KR_CUTOFF, values, {"000660": [kr_daily("120000")]}
    )

    observation = values["000660"]["intraday_move"]
    assert observation.event_at == kst(13, 56)
    assert observation.value == (Decimal("123000") / Decimal("120000")) - 1


@pytest.mark.asyncio
async def test_a_bar_that_has_not_closed_yet_is_not_read():
    rows = [
        minute(
            "000660",
            kst(13, 59),
            "129000",
            received=kst(13, 59) + timedelta(seconds=30),
        )
    ]
    db = FakeDb(
        first=kst(9), minutes=rows, trade=[{"symbol": "000660", "venue": "KRX"}]
    )
    values = {"000660": {}}

    evidence = await provisional._add_intraday_move(
        db, "kr", kst(14, 0), values, {"000660": [kr_daily("120000")]}
    )

    # 13:59 + 1 minute + 10 seconds is 14:00:10, after the cutoff.
    assert values["000660"] == {}
    assert evidence["symbols"]["000660"]["reason"] == "stale"


# --- why the factor did not count -----------------------------------------


@pytest.mark.asyncio
async def test_stale_when_the_last_trade_is_older_than_fifteen_minutes():
    db = FakeDb(
        first=kst(9),
        minutes=[minute("000660", kst(13, 44), "123000")],
        trade=[{"symbol": "000660", "venue": "KRX"}],
    )
    values = {"000660": {}}

    evidence = await provisional._add_intraday_move(
        db, "kr", KR_CUTOFF, values, {"000660": [kr_daily("120000")]}
    )

    assert values["000660"] == {}
    assert evidence["symbols"]["000660"] == {"reason": "stale", "source": None}
    assert evidence["covered_symbols"] == 0


@pytest.mark.asyncio
async def test_time_unproven_when_the_closed_bar_arrived_after_the_cutoff():
    rows = [
        minute(
            "000660", kst(13, 58), "123500", received=KR_CUTOFF + timedelta(seconds=5)
        )
    ]
    db = FakeDb(first=kst(9), minutes=rows)
    values = {"000660": {}}

    evidence = await provisional._add_intraday_move(
        db, "kr", KR_CUTOFF, values, {"000660": [kr_daily("120000")]}
    )

    assert values["000660"] == {}
    assert evidence["symbols"]["000660"]["reason"] == "time_unproven"


@pytest.mark.asyncio
async def test_a_late_bar_falls_back_to_an_admissible_one_within_the_bound():
    rows = [
        minute(
            "000660", kst(13, 58), "130000", received=KR_CUTOFF + timedelta(seconds=5)
        ),
        minute("000660", kst(13, 55), "124000"),
    ]
    db = FakeDb(first=kst(9), minutes=rows)
    values = {"000660": {}}

    await provisional._add_intraday_move(
        db, "kr", KR_CUTOFF, values, {"000660": [kr_daily("120000")]}
    )

    observation = values["000660"]["intraday_move"]
    assert observation.event_at == kst(13, 55)
    assert observation.value == (Decimal("124000") / Decimal("120000")) - 1


@pytest.mark.asyncio
async def test_not_collected_without_a_trade_bar_today():
    db = FakeDb(first=None, minutes=[], trade=[])
    values = {"000660": {}}

    evidence = await provisional._add_intraday_move(
        db, "kr", KR_CUTOFF, values, {"000660": [kr_daily("120000")]}
    )

    assert values["000660"] == {}
    assert evidence["symbols"]["000660"]["reason"] == "not_collected"
    assert evidence["first_stored_session"] is None
    assert evidence["first_stored_session_reason"] == "no_stored_session"


@pytest.mark.asyncio
async def test_absent_minute_table_is_not_collected_not_an_error():
    db = FakeDb(error=ProgrammingError("select", {}, _AbsentTable()))
    values = {"000660": {}}

    evidence = await provisional._add_intraday_move(
        db, "kr", KR_CUTOFF, values, {"000660": [kr_daily("120000")]}
    )

    assert values["000660"] == {}
    assert evidence["source_state"] == "not_collected"
    assert evidence["source_reason"] == "source_table_absent"
    assert evidence["first_stored_session_reason"] == "source_not_collected"


@pytest.mark.asyncio
async def test_other_database_errors_are_not_swallowed():
    error = ProgrammingError("select", {}, _AbsentTable())
    error.orig.sqlstate = "42703"
    db = FakeDb(error=error)

    with pytest.raises(ProgrammingError):
        await provisional._add_intraday_move(
            db, "kr", KR_CUTOFF, {"000660": {}}, {"000660": [kr_daily("120000")]}
        )


@pytest.mark.asyncio
async def test_a_closed_market_reports_stale_without_reading():
    between = kst(15, 35)  # 15:30-15:40: neither a KRX nor an NXT session
    db = FakeDb()
    values = {"000660": {}}

    evidence = await provisional._add_intraday_move(
        db, "kr", between, values, {"000660": [kr_daily("120000")]}
    )

    assert values["000660"] == {}
    assert evidence["source_reason"] == "outside_session"
    assert evidence["symbols"]["000660"]["reason"] == "stale"
    assert db.calls == []


# --- the reference close ---------------------------------------------------


@pytest.mark.asyncio
async def test_the_reference_never_uses_the_cutoff_session():
    cutoff = kst(16, 30)  # KRX after-market: the same-day auction bar exists
    auction = Bar(
        Decimal("130000"),
        Decimal("130000"),
        None,
        kst(15, 30),
        kst(15, 32),
        "auction_bar_provisional",
    )
    rows = [minute("000660", kst(16, 28), "126000")]
    db = FakeDb(first=kst(9), minutes=rows)
    values = {"000660": {}}

    await provisional._add_intraday_move(
        db, "kr", cutoff, values, {"000660": [kr_daily("120000"), auction]}
    )

    assert (
        values["000660"]["intraday_move"].value
        == (Decimal("126000") / Decimal("120000")) - 1
    )


def test_the_reference_session_ignores_the_cutoff_sessions_bar():
    cutoff = kst(16, 30)
    today_bar = Bar(
        Decimal("130000"), Decimal("130000"), None, kst(15, 30), kst(15, 32), "official"
    )

    settled = provisional.settled_close_on(
        [kr_daily("120000"), today_bar], PREVIOUS, cutoff
    )

    assert settled is not None
    assert settled.close == Decimal("120000")
    # A bar of the cutoff's own session is never the previous session's close.
    assert provisional.settled_close_on([today_bar], PREVIOUS, cutoff) is None


@pytest.mark.asyncio
async def test_the_krx_official_close_wins_when_received_before_the_cutoff():
    rows = [minute("000660", kst(13, 58), "123500")]
    db = FakeDb(
        first=kst(9),
        minutes=rows,
        official=[
            {
                "symbol": "000660",
                "session_date": PREVIOUS,
                "close_price": Decimal("121000"),
            }
        ],
    )
    values = {"000660": {}}

    await provisional._add_intraday_move(
        db, "kr", KR_CUTOFF, values, {"000660": [kr_daily("120000")]}
    )

    assert (
        values["000660"]["intraday_move"].value
        == (Decimal("123500") / Decimal("121000")) - 1
    )


@pytest.mark.asyncio
async def test_the_official_close_answers_without_a_synced_bar():
    # Friday's synced KRX bar is missing or late; the official close received
    # before the cutoff still gives the previous session's reference, instead
    # of a Thursday bar (a multi-session "intraday" move).
    rows = [minute("000660", kst(13, 58), "123500")]
    db = FakeDb(
        first=PREVIOUS,
        minutes=rows,
        official=[{"symbol": "000660", "close_price": Decimal("121000")}],
    )
    values = {"000660": {}}

    await provisional._add_intraday_move(db, "kr", KR_CUTOFF, values, {})

    assert (
        values["000660"]["intraday_move"].value
        == (Decimal("123500") / Decimal("121000")) - 1
    )


@pytest.mark.asyncio
async def test_the_krx_reference_session_comes_from_the_calendar():
    # The reference session is Friday; only Thursday's synced bar exists, so the
    # factor is unused rather than measuring a multi-session return.
    thursday = date(2026, 11, 26)
    rows = [minute("000660", kst(13, 58), "123500")]
    db = FakeDb(first=PREVIOUS, minutes=rows, official=[])
    values = {"000660": {}}

    evidence = await provisional._add_intraday_move(
        db, "kr", KR_CUTOFF, values, {"000660": [kr_daily("120000", thursday)]}
    )

    assert values["000660"] == {}
    assert evidence["symbols"]["000660"]["reason"] == "not_collected"
    assert sql_for(db, "krx_official_daily")[0]["day"] == PREVIOUS


@pytest.mark.asyncio
async def test_no_reference_close_is_not_collected():
    rows = [minute("000660", kst(13, 58), "123500")]
    db = FakeDb(first=kst(9), minutes=rows)
    values = {"000660": {}}

    evidence = await provisional._add_intraday_move(db, "kr", KR_CUTOFF, values, {})

    assert values["000660"] == {}
    assert evidence["symbols"]["000660"]["reason"] == "not_collected"


@pytest.mark.asyncio
async def test_a_krx_auction_revision_stored_after_the_cutoff_is_not_known():
    rows = [
        minute(
            "000660",
            kst(13, 58),
            "123000",
            revised_close=Decimal("127000"),
            revised_volume=Decimal("200"),
            revised_at=KR_CUTOFF + timedelta(seconds=1),
        )
    ]
    db = FakeDb(first=kst(9), minutes=rows)
    values = {"000660": {}}

    await provisional._add_intraday_move(
        db, "kr", KR_CUTOFF, values, {"000660": [kr_daily("120000")]}
    )

    assert (
        values["000660"]["intraday_move"].value
        == (Decimal("123000") / Decimal("120000")) - 1
    )


# --- the score ------------------------------------------------------------


def test_the_move_ranks_at_half_weight():
    known = KR_CUTOFF - timedelta(hours=1)

    def priced() -> dict[str, Observation]:
        return {
            name: Observation(Decimal(1), known, known, "fixture")
            for name in PRICE_FACTORS
        }

    def candidate(symbol: str, move: str | None) -> Candidate:
        factors = priced()
        if move is not None:
            factors["intraday_move"] = Observation(
                Decimal(move), known, known, "intraday_move:KRX"
            )
        return Candidate(symbol, factors)

    policy = load_policy()
    # Without the move the five price factors tie, so the two symbols tie.
    tied = build_payload(
        {"buy": [candidate("A", None), candidate("B", None)]},
        KR_CUTOFF,
        "kr",
        policy,
    )["buy"]
    assert [row["rank"] for row in tied] == [1, 1]
    assert [row["buy_strength"] for row in tied] == ["1/2", "1/2"]

    payload = build_payload(
        {"buy": [candidate("A", "0.02"), candidate("B", "-0.02")]},
        KR_CUTOFF,
        "kr",
        policy,
    )["buy"]
    winner, loser = payload
    # The validated factors tie at 1/2; the move adds 0.5 of pure percentile.
    assert winner["symbol"] == "A"
    assert winner["rank"] == 1
    assert loser["rank"] == 2
    assert winner["buy_strength"] == "6/11"
    assert loser["buy_strength"] == "5/11"
    assert winner["provisional_factors"]["intraday_move"] == {
        "state": "used",
        "reason": None,
        "value": "0.02",
        "weight": "0.5",
        "source": "intraday_move:KRX",
        "label": provisional.USED_LABEL,
    }


@pytest.mark.asyncio
async def test_add_provisional_factors_reads_the_move_for_upbit():
    rows = [minute("KRW-BTC", datetime(2026, 11, 30, 17, 58, tzinfo=UTC), "102")]
    db = FakeDb(first=datetime(2026, 11, 29, tzinfo=UTC), minutes=rows)
    values = {"KRW-BTC": {}}

    sources = await provisional.add_provisional_factors(
        db,
        "upbit",
        CRYPTO_CUTOFF,
        values,
        {"KRW-BTC": [crypto_daily("100", date(2026, 11, 29))]},
    )

    assert set(sources) == {"intraday_move"}
    assert sources["intraday_move"]["source_state"] == "wired"
    assert sources["intraday_move"]["first_stored_session"] == date(2026, 11, 29)
    assert values["KRW-BTC"]["intraday_move"].value == Decimal("0.02")


@pytest.mark.asyncio
async def test_no_candidates_reads_nothing_and_still_reports_the_source():
    db = FakeDb()
    values: dict[str, dict[str, Observation]] = {}

    evidence = await provisional._add_intraday_move(db, "kr", KR_CUTOFF, values, {})

    assert db.calls == []
    assert evidence["source_state"] == "wired"
    assert evidence["covered_symbols"] == 0
