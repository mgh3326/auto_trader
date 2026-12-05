"""Returns and adverse excursion from the fill time, against hand values."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.services.candidate_outcomes import horizons
from app.services.level_plans.outcomes import Minute
from app.services.research_candles import session_segment

#: 10:00 KST on 2026-12-01; the fill is 30 seconds into the 10:05 minute.
OPEN = datetime(2026, 12, 1, 0, tzinfo=UTC)
TEN = datetime(2026, 12, 1, 1, tzinfo=UTC)
FILL = TEN + timedelta(minutes=5, seconds=30)
CONTINUOUS_END = datetime(2026, 12, 1, 6, 20, tzinfo=UTC)
AUCTION = datetime(2026, 12, 1, 6, 30, tzinfo=UTC)
AFTER = datetime(2026, 12, 1, 8, tzinfo=UTC)


def bar(start, close="100", low=None, high=None, volume=1):
    close = Decimal(close)
    return Minute(
        start,
        start + timedelta(minutes=1),
        Decimal(low) if low else close,
        Decimal(high) if high else close,
        close,
        Decimal(volume),
    )


def session_bars(skip=(), auction="104"):
    """Every minute from 10:00; the minutes after each horizon move on."""
    special = {
        TEN + timedelta(minutes=5): {"close": "100", "low": "50"},  # before the fill
        TEN + timedelta(minutes=10): {"close": "100", "low": "99"},
        TEN + timedelta(minutes=19): {"close": "101"},  # last minute of 15m
        TEN + timedelta(minutes=40): {"close": "100", "low": "97", "high": "106"},
        TEN + timedelta(minutes=64): {"close": "102"},  # last minute of 1h
    }
    bars = []
    minute = TEN
    while minute < CONTINUOUS_END:
        if minute not in skip:
            bars.append(bar(minute, **special.get(minute, {})))
        minute += timedelta(minutes=1)
    if auction:
        bars.append(bar(AUCTION, auction))
    return bars


def run(bars, *, side="buy", fill=FILL, at=AFTER, market="kr", **data):
    found = horizons.compute(
        market, side, Decimal(100), fill, horizons.FillBars(bars, **data), at
    )
    return {item.horizon: item for item in found}


def values(item):
    return item.status, item.return_pct, item.mae_pct, item.reason


def test_buy_returns_and_adverse_excursion_match_hand_values():
    found = run(session_bars())
    # 15m: last close 101, lowest low 99; the 10:05 minute began before the fill.
    assert values(found["15m"]) == ("closed", Decimal("1"), Decimal("-1"), None)
    assert values(found["1h"]) == ("closed", Decimal("2"), Decimal("-3"), None)
    # Close: the 15:30 single-price auction minute.
    assert values(found["close"]) == ("closed", Decimal("4"), Decimal("-3"), None)
    assert found["close"].price == 104 and found["close"].ends_at == AUCTION


def test_a_sell_gains_when_the_price_falls_and_suffers_when_it_rises():
    found = run(session_bars(auction="98"), side="sell")
    assert values(found["15m"])[:3] == ("closed", Decimal("-1"), Decimal("-1"))
    assert values(found["close"])[:3] == ("closed", Decimal("2"), Decimal("-6"))


def test_horizons_that_have_not_ended_are_pending():
    found = run(session_bars(), at=TEN + timedelta(minutes=30))
    assert found["15m"].status == "closed"
    for name in ("1h", "close"):
        assert values(found[name]) == ("pending", None, None, "horizon_not_closed")
    # The auction minute has not closed at 15:30:30 KST.
    early = run(session_bars(), at=AUCTION + timedelta(seconds=30))
    assert early["close"].status == "pending"


def test_a_missing_minute_is_null_with_a_reason():
    found = run(session_bars(skip={TEN + timedelta(minutes=30)}))
    assert found["15m"].status == "closed"
    for name in ("1h", "close"):
        assert values(found[name]) == ("unavailable", None, None, "missing_bars")
        assert found[name].price is None


def test_a_missing_auction_minute_or_no_trade_is_named():
    assert run(session_bars(auction=None))["close"].reason == (
        "closing_auction_bar_missing"
    )
    quiet = [bar(TEN + timedelta(minutes=m), volume=0) for m in range(6, 20)]
    assert run(quiet)["15m"].reason == "no_trades_in_window"


def test_a_window_that_leaves_the_session_is_unavailable():
    found = run(session_bars(), fill=datetime(2026, 12, 1, 6, 10, tzinfo=UTC))
    assert found["1h"].reason == "window_crosses_session_end"
    assert found["close"].status == "closed"
    outside = run([], fill=datetime(2026, 12, 1, 7, tzinfo=UTC))
    assert {item.reason for item in outside.values()} == {"fill_outside_session"}


def test_unknown_fill_time_and_unreadable_bars_are_reasons_not_zeroes():
    blank = run(session_bars(), fill=None)
    assert {values(item) for item in blank.values()} == {
        ("unavailable", None, None, "fill_time_unknown")
    }
    unread = run((), unavailable="bars_unavailable")
    assert {item.reason for item in unread.values()} == {"bars_unavailable"}


def test_upbit_needs_collection_proof_through_the_horizon():
    bars = [bar(FILL.replace(second=0) + timedelta(minutes=m), "101") for m in (1, 9)]
    unproven = run(bars, market="upbit")
    assert unproven["15m"].reason == "collection_coverage_unproven"
    proven = run(bars, market="upbit", covered_until=TEN + timedelta(minutes=20))
    assert proven["15m"].return_pct == 1
    assert proven["close"].status == "pending"
    assert proven["close"].ends_at == datetime(2026, 12, 2, tzinfo=UTC)


def test_the_us_close_follows_an_early_close_session():
    # 2026-11-27 closes at 13:00 ET (18:00 UTC).
    session = horizons.session_of("us", datetime(2026, 11, 27, 15, tzinfo=UTC))
    assert session.end == datetime(2026, 11, 27, 18, tzinfo=UTC)
    assert horizons.session_of("kr", OPEN - timedelta(days=2)) == (
        "fill_outside_session"
    )


def test_a_delayed_csat_session_is_measured_in_its_own_hours():
    # 2026-11-19 trades 10:00-16:30 KST; the fill is at 15:45.
    fill = datetime(2026, 11, 19, 6, 45, tzinfo=UTC)
    session = horizons.session_of("kr", fill)
    opens, closes = session_segment.krx_equity_window(
        fill.date(), session_segment.KRX_REGULAR
    )
    assert closes == datetime(2026, 11, 19, 7, 30, tzinfo=UTC)
    assert (session.end, session.auction_at) == (closes, closes)
    assert session.continuous == ((opens, closes - timedelta(minutes=10)),)
    assert horizons.KRX_CSAT_DAYS == session_segment._KRX_CSAT_DAYS
