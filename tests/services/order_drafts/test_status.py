"""hk 8577 — pure draft status, session and touch rules (no database)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from app.services.order_drafts.status import (
    STATUS_REASONS,
    STATUSES,
    DraftStatus,
    PriceEvidence,
    TouchBar,
    derive_status,
    first_touch,
    lifetime,
    session_state,
    touch_coverage_reason,
)
from app.services.research_candles.session_segment import session_segment_of

pytestmark = pytest.mark.unit

KST = ZoneInfo("Asia/Seoul")
ET = ZoneInfo("America/New_York")
MINUTE = timedelta(minutes=1)


def kst(hour: int, minute: int = 0, *, day: int = 9) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=KST).astimezone(UTC)


def et(hour: int, minute: int = 0, *, day: int = 9) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=ET).astimezone(UTC)


#: Wednesday 2026-12-09, inside the KRX regular session.
NOW = kst(10)


def bar(price: str, *, age: timedelta = MINUTE, now: datetime = NOW, **overrides):
    return PriceEvidence(
        **{
            "price": Decimal(price),
            "observed_at": now - age,
            "received_at": now - age,
            "source": "research.kr_candles_1m:KRX",
            **overrides,
        }
    )


def daily(price: str, day: date) -> PriceEvidence:
    return bar(price, source="public.kr_candles_1d", session_date=day)


def status(
    *,
    side: str = "buy",
    limit: str | None = "70000",
    stop: str | None = None,
    session: str = "krx_regular",
    now: datetime = NOW,
    valid_until: datetime | None = None,
    intraday: PriceEvidence | None = None,
    day_close: PriceEvidence | None = None,
) -> DraftStatus:
    result = derive_status(
        side=side,
        limit_price=None if limit is None else Decimal(limit),
        stop_price=None if stop is None else Decimal(stop),
        valid_until=valid_until or now + timedelta(days=7),
        state=session_state(session, now),
        intraday=intraday,
        daily=day_close,
        now=now,
    )
    assert result.status in STATUSES and result.reason in STATUS_REASONS
    return result


def pair(result: DraftStatus) -> tuple[str, str]:
    return result.status, result.reason


def test_no_price() -> None:
    result = status()
    assert pair(result) == ("data_missing", "no_price")
    assert result.evidence is None


def test_an_unknown_receipt_time_is_no_price() -> None:
    result = status(intraday=bar("69000", received_at=None))
    assert pair(result) == ("data_missing", "no_price")


def test_price_stale_after_fifteen_minutes() -> None:
    fresh = status(intraday=bar("69000", age=timedelta(minutes=15)))
    assert pair(fresh) == ("today_possible", "price_within_limit")
    stale = status(intraday=bar("69000", age=timedelta(minutes=15, seconds=1)))
    assert pair(stale) == ("data_missing", "price_stale")
    assert stale.evidence is not None


def test_calendar_unknown() -> None:
    far = datetime(2040, 1, 4, 1, 0, tzinfo=UTC)
    result = status(now=far, intraday=bar("69000", now=far))
    assert pair(result) == ("data_missing", "calendar_unknown")


@pytest.mark.parametrize("price", ["69000", "70000"])
def test_price_within_limit_buy(price: str) -> None:
    result = status(intraday=bar(price))
    assert pair(result) == ("today_possible", "price_within_limit")
    assert result.evidence.price == Decimal(price)
    assert result.distance_bp is None


@pytest.mark.parametrize(
    ("price", "stop"),
    [("80000", None), ("81000", "65000"), ("65000", "65000"), ("64000", "65000")],
)
def test_price_within_limit_sell_target_or_stop(price: str, stop: str | None) -> None:
    result = status(side="sell", limit="80000", stop=stop, intraday=bar(price))
    assert pair(result) == ("today_possible", "price_within_limit")


def test_price_outside_limit_buy_with_distance_in_bp() -> None:
    result = status(intraday=bar("70700"))
    assert pair(result) == ("price_wait", "price_outside_limit")
    assert result.distance_bp == "100"


def test_price_outside_limit_sell_with_exact_distance() -> None:
    result = status(side="sell", limit="30000", stop="20000", intraday=bar("29999"))
    assert pair(result) == ("price_wait", "price_outside_limit")
    # 1/30000 of the limit is 0.333... bp, rounded away from zero.
    assert result.distance_bp == "0.3334"


def test_a_stop_only_sell_waits_with_the_distance_to_its_stop() -> None:
    result = status(side="sell", limit=None, stop="60000", intraday=bar("66000"))
    assert pair(result) == ("price_wait", "price_outside_limit")
    assert result.distance_bp == "1000"


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_a_draft_with_no_price_to_compare_is_data_missing(side: str) -> None:
    result = status(side=side, limit=None, intraday=bar("69000"))
    assert pair(result) == ("data_missing", "no_limit_price")


@pytest.mark.parametrize(
    "now",
    [
        kst(10, day=12),  # Saturday
        kst(15, 30),  # the session has ended
        kst(18),
    ],
)
def test_session_closed_is_price_wait_not_data_missing(now: datetime) -> None:
    result = status(now=now)
    assert pair(result) == ("price_wait", "session_closed")


def test_a_draft_that_expires_before_the_open_cannot_go_today() -> None:
    result = status(
        now=kst(8),
        valid_until=kst(9),
        day_close=daily("69000", date(2026, 12, 8)),
    )
    assert pair(result) == ("price_wait", "session_closed")


def test_before_the_open_the_previous_settled_close_decides() -> None:
    current = status(now=kst(8), day_close=daily("69000", date(2026, 12, 8)))
    assert pair(current) == ("today_possible", "price_within_limit")
    old = status(now=kst(8), day_close=daily("69000", date(2026, 12, 7)))
    assert pair(old) == ("data_missing", "price_stale")
    assert pair(status(now=kst(8))) == ("data_missing", "no_price")


def test_an_open_session_never_falls_back_to_the_daily_close() -> None:
    result = status(day_close=daily("69000", date(2026, 12, 8)))
    assert pair(result) == ("data_missing", "no_price")


def test_crypto_is_always_open_and_needs_a_fresh_minute() -> None:
    saturday = kst(3, day=12)
    fresh = status(
        session="crypto_24h", now=saturday, intraday=bar("69000", now=saturday)
    )
    assert pair(fresh) == ("today_possible", "price_within_limit")
    assert pair(status(session="crypto_24h", now=saturday)) == (
        "data_missing",
        "no_price",
    )


def test_the_us_day_market_needs_a_fresh_bar_to_prove_its_hours() -> None:
    inside = et(22, day=8)  # the day market of ET 2026-12-09
    fresh = status(session="us_day", now=inside, intraday=bar("69000", now=inside))
    assert pair(fresh) == ("today_possible", "price_within_limit")
    assert pair(status(session="us_day", now=inside)) == (
        "data_missing",
        "calendar_unknown",
    )
    old = bar("69000", now=inside, age=timedelta(hours=1))
    assert pair(status(session="us_day", now=inside, intraday=old)) == (
        "data_missing",
        "calendar_unknown",
    )
    # After 04:00 ET it is over; Friday evening belongs to Saturday.
    for now in (et(5), et(22, day=11)):
        assert pair(status(session="us_day", now=now)) == (
            "price_wait",
            "session_closed",
        )


@pytest.mark.parametrize(
    ("name", "before", "inside", "after"),
    [
        ("krx_regular", kst(8, 59), kst(9), kst(15, 30)),
        ("nxt_pre", kst(7, 59), kst(8), kst(8, 50)),
        ("nxt_after", kst(15, 39), kst(15, 40), kst(20)),
        ("us_pre", et(3, 59), et(4), et(9, 30)),
        ("us_regular", et(9, 29), et(9, 30), et(16)),
        ("us_post", et(15, 59), et(16), et(20)),
    ],
)
def test_session_windows(
    name: str, before: datetime, inside: datetime, after: datetime
) -> None:
    assert session_state(name, before).phase == "before_open"
    assert session_state(name, inside).phase == "open"
    assert session_state(name, after).phase == "ended"


@pytest.mark.parametrize(
    ("name", "market", "venue", "segment"),
    [
        ("krx_regular", "kr", "KRX", "KRX_REGULAR"),
        ("nxt_pre", "kr", "NTX", "NXT_PRE"),
        ("nxt_after", "kr", "NTX", "NXT_POST"),
        ("us_pre", "us", "NASD", "US_PRE"),
        ("us_regular", "us", "NASD", "US_REGULAR"),
        ("us_post", "us", "NASD", "US_POST"),
    ],
)
def test_open_minutes_match_the_stored_segment_labels(
    name: str, market: str, venue: str, segment: str
) -> None:
    start = datetime(2026, 12, 9, 0, 0, tzinfo=UTC) - timedelta(hours=9)
    for index in range(36 * 60):
        moment = start + index * MINUTE
        local = moment.astimezone(KST if market == "kr" else ET)
        if local.date() != date(2026, 12, 9):
            continue
        assert (session_state(name, moment).phase == "open") == (
            session_segment_of(market, venue, moment) == segment
        ), local


# --- touch ---------------------------------------------------------------

CREATED = kst(9, 30)
VALID_UNTIL = kst(14)


def touch_bar(start: datetime, *, low: str = "70500", high: str = "71000") -> TouchBar:
    return TouchBar(start, Decimal(low), Decimal(high))


def touched(bars, *, side: str = "buy", limit: str = "70000", closed_at=()):
    start, end = lifetime(
        created_at=CREATED,
        valid_until=VALID_UNTIL,
        closed_at=list(closed_at),
        now=kst(15),
    )
    return first_touch(
        bars, side=side, limit_price=Decimal(limit), start=start, end=end
    )


def test_a_crossing_bar_inside_the_lifetime_is_the_touch() -> None:
    bars = [
        touch_bar(kst(11), low="69000"),
        touch_bar(kst(10), low="70000"),
        touch_bar(kst(9, 45)),
    ]
    assert touched(bars) == kst(10)


def test_a_sell_is_touched_by_the_high() -> None:
    bars = [touch_bar(kst(10), high="80000")]
    assert touched(bars, side="sell", limit="80000") == kst(10)
    assert touched(bars, side="sell", limit="80001") is None


@pytest.mark.parametrize(
    "start",
    [
        kst(9, 29),  # before the version was created
        kst(14),  # after valid_until
        kst(14, 30),
    ],
)
def test_bars_outside_the_lifetime_are_ignored(start: datetime) -> None:
    assert touched([touch_bar(start, low="60000")]) is None


def test_a_closing_event_ends_the_lifetime() -> None:
    bars = [touch_bar(kst(11), low="60000")]
    assert touched(bars) == kst(11)
    assert touched(bars, closed_at=[kst(10, 30)]) is None


# --- touch coverage (hk 8579) ---------------------------------------------


def minutes(start: datetime, end: datetime) -> set[datetime]:
    """Every minute start of ``[start, end)``."""
    return {start + index * MINUTE for index in range(int((end - start) / MINUTE))}


@pytest.mark.parametrize(
    ("name", "start", "end", "required"),
    [
        # A creation time inside a minute does not require that minute.
        (
            "krx_regular",
            kst(10) + timedelta(seconds=7),
            kst(10, 5),
            (kst(10, 1), kst(10, 5)),
        ),
        # The minute still open at the end is not required either.
        (
            "krx_regular",
            kst(10),
            kst(10, 5) + timedelta(seconds=59),
            (kst(10), kst(10, 5)),
        ),
        # No continuous trading in the closing auction.
        ("krx_regular", kst(15, 18), kst(16), (kst(15, 18), kst(15, 20))),
        # nxt_pre does not require the after-market of the same day.
        ("nxt_pre", kst(8, 45), kst(19), (kst(8, 45), kst(8, 50))),
        ("nxt_after", kst(8), kst(15, 45), (kst(15, 40), kst(15, 45))),
        ("us_pre", et(9, 25), et(12), (et(9, 25), et(9, 30))),
        ("us_regular", et(9, 30), et(9, 35), (et(9, 30), et(9, 35))),
        ("us_post", et(12), et(16, 5), (et(16), et(16, 5))),
        ("crypto_24h", kst(3), kst(3, 5), (kst(3), kst(3, 5))),
    ],
)
def test_every_session_minute_of_the_lifetime_is_required(
    name: str, start: datetime, end: datetime, required: tuple[datetime, datetime]
) -> None:
    present = minutes(*required)
    assert touch_coverage_reason(name, present, start=start, end=end) is None
    for missing in (min(present), max(present)):
        assert (
            touch_coverage_reason(name, present - {missing}, start=start, end=end)
            == "coverage_gap"
        )
    assert touch_coverage_reason(name, set(), start=start, end=end) == "no_stored_bars"


def test_a_lifetime_over_a_weekend_requires_both_sessions() -> None:
    # Friday 15:00 to Monday 09:05 KST.
    start = kst(15, day=11)
    end = kst(9, 5, day=14)
    friday = minutes(kst(15, day=11), kst(15, 20, day=11))
    monday = minutes(kst(9, day=14), end)
    assert (
        touch_coverage_reason("krx_regular", friday | monday, start=start, end=end)
        is None
    )
    assert (
        touch_coverage_reason("krx_regular", friday, start=start, end=end)
        == "coverage_gap"
    )


@pytest.mark.parametrize(
    ("name", "start", "end"),
    [
        ("krx_regular", kst(8), kst(8, 59)),  # before the open
        ("krx_regular", kst(16), kst(18)),  # after the close
        ("krx_regular", kst(9, day=12), kst(15, day=13)),  # a weekend
        ("krx_regular", kst(10), kst(10) + timedelta(seconds=59)),
        ("crypto_24h", kst(10, 0) + timedelta(seconds=1), kst(10, 1)),
    ],
)
def test_a_lifetime_without_a_whole_session_minute_proves_nothing(
    name: str, start: datetime, end: datetime
) -> None:
    assert (
        touch_coverage_reason(name, set(), start=start, end=end)
        == "session_not_started"
    )


def test_hours_that_are_not_stored_or_classified_prove_nothing() -> None:
    day_market = (et(1), et(2))
    # A year the exchange calendar does not cover.
    far = datetime(2040, 1, 4, 1, 0, tzinfo=UTC)
    for name, start, end in (
        ("us_day", *day_market),
        ("krx_regular", far, far + 5 * MINUTE),
    ):
        stored = minutes(start, end)
        assert (
            touch_coverage_reason(name, stored, start=start, end=end) == "coverage_gap"
        )
        assert (
            touch_coverage_reason(name, set(), start=start, end=end) == "no_stored_bars"
        )
