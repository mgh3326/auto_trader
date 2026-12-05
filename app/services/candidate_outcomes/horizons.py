"""Returns and adverse excursion after a real fill (pure, hk 8468).

Horizons are 15 minutes, one hour and the close of the session the fill happened
in, all measured from the fill time over stored 1-minute bars. Only whole minutes
that start at or after the fill count. A horizon that has not ended is
``pending``; one whose minutes are not all stored is ``unavailable`` with the
reason. Nothing is ever filled in.
"""

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from app.services.candidate_outcomes.models import Horizon, HorizonName, HorizonReason
from app.services.level_plans.outcomes import Minute, OutcomeMarket
from app.services.market_events.session_calendar import (
    regular_session_bounds,
    trading_session_status,
)

_KST = ZoneInfo("Asia/Seoul")
_ET = ZoneInfo("America/New_York")
_ONE_MINUTE = timedelta(minutes=1)
_PCT = Decimal("0.000001")

#: KR regular session. The closing single-price auction runs for the last ten
#: minutes without continuous trading and its bar starts at the close.
KR_OPEN, KR_CLOSE = time(9), time(15, 30)
KR_AUCTION = timedelta(minutes=10)
#: CSAT days trade an hour later, which XKRX omits. Mirrors the dated window of
#: ``research_candles.session_segment`` (importing it would load broker
#: packages here); a test keeps the two equal.
KRX_CSAT_DAYS = frozenset({date(2024, 11, 14), date(2025, 11, 13), date(2026, 11, 19)})
NXT_SEGMENTS = (
    (time(8), time(8, 50)),
    (time(9), time(15, 20)),
    (time(15, 40), time(20)),
)
US_PRE_OPEN, US_POST_END, US_EARLY_POST_END = time(4), time(20), time(17)
HORIZON_LENGTHS: tuple[tuple[HorizonName, timedelta | None], ...] = (
    ("15m", timedelta(minutes=15)),
    ("1h", timedelta(hours=1)),
    ("close", None),
)


@dataclass(frozen=True)
class Session:
    end: datetime
    #: Windows in which every minute must be stored.
    continuous: tuple[tuple[datetime, datetime], ...]
    #: Start of the closing auction minute that carries the close price.
    auction_at: datetime | None = None


@dataclass(frozen=True)
class FillBars:
    """Stored minutes after one fill; ``covered_until`` is Upbit's proof."""

    bars: Sequence[Minute] = ()
    covered_until: datetime | None = None
    unavailable: HorizonReason | None = None


def _at(day: date, moment: time, zone: ZoneInfo) -> datetime:
    return datetime.combine(day, moment, zone).astimezone(UTC)


def _krx_regular(day: date) -> tuple[datetime, datetime] | None:
    """Open and close (UTC) of a KRX regular session day."""
    bounds = regular_session_bounds("kr", day)
    if bounds is None:
        return None
    opens, closes = bounds
    if day in KRX_CSAT_DAYS:
        # Shift only while the calendar still reports the normal hours.
        if opens.astimezone(_KST).time() == KR_OPEN:
            opens += timedelta(hours=1)
        if closes.astimezone(_KST).time() == KR_CLOSE:
            closes += timedelta(hours=1)
    return opens.astimezone(UTC), closes.astimezone(UTC)


def session_of(market: OutcomeMarket, fill_at: datetime) -> Session | HorizonReason:
    """The session a fill instant belongs to, or why there is none."""
    if market == "upbit":
        midnight = datetime.combine(
            fill_at.astimezone(UTC).date() + timedelta(days=1), time.min, UTC
        )
        return Session(midnight, ((fill_at.astimezone(UTC), midnight),))
    zone = _ET if market == "us" else _KST
    day = fill_at.astimezone(zone).date()
    status = trading_session_status("us" if market == "us" else "kr", day)
    if status == "closed":
        return "fill_outside_session"
    if status != "open":
        return "session_calendar_unknown"
    if market == "kr":
        bounds = _krx_regular(day)
        if bounds is None:
            return "session_calendar_unknown"
        opens, closes = bounds
        if not opens <= fill_at < closes + _ONE_MINUTE:
            return "fill_outside_session"
        return Session(closes, ((opens, closes - KR_AUCTION),), auction_at=closes)
    if market == "kr_nxt":
        windows = tuple(
            (_at(day, opens, zone), _at(day, closes, zone))
            for opens, closes in NXT_SEGMENTS
        )
        for opens, closes in windows:
            if opens <= fill_at < closes:
                return Session(closes, windows)
        return "fill_outside_session"
    bounds = regular_session_bounds("us", day)
    if bounds is None:
        return "session_calendar_unknown"
    opens, closes = bounds
    early = closes.astimezone(zone).time() < time(16)
    pre = _at(day, US_PRE_OPEN, zone)
    post = _at(day, US_EARLY_POST_END if early else US_POST_END, zone)
    if pre <= fill_at < closes:
        return Session(closes, ((pre, closes),))
    if closes <= fill_at < post:
        return Session(post, ((closes, post),))
    return "fill_outside_session"


def ceil_minute(moment: datetime) -> datetime:
    floor = moment.replace(second=0, microsecond=0)
    return floor if floor == moment else floor + _ONE_MINUTE


def _complete(
    session: Session, start: datetime, end: datetime, present: Collection[datetime]
) -> bool:
    for opens, closes in session.continuous:
        minute = max(opens, ceil_minute(start))
        while minute + _ONE_MINUTE <= min(closes, end):
            if minute not in present:
                return False
            minute += _ONE_MINUTE
    return True


def _pct(value: Decimal) -> Decimal:
    return value.quantize(_PCT)


def _measure(
    side: str, price: Decimal, window: Sequence[Minute]
) -> tuple[Decimal, Decimal, Decimal]:
    close = window[-1].close
    if side == "sell":
        change = (price - close) / price * 100
        adverse = (price - max(bar.high for bar in window)) / price * 100
    else:
        change = (close - price) / price * 100
        adverse = (min(bar.low for bar in window) - price) / price * 100
    return close, _pct(change), _pct(min(Decimal(0), adverse))


def compute(
    market: OutcomeMarket,
    side: str,
    fill_price: Decimal | None,
    fill_at: datetime | None,
    data: FillBars,
    evaluated_at: datetime,
) -> list[Horizon]:
    """The three horizons of one filled candidate."""

    def blank(reason: HorizonReason) -> list[Horizon]:
        return [
            Horizon(horizon=name, status="unavailable", reason=reason)
            for name, _ in HORIZON_LENGTHS
        ]

    if fill_at is None:
        return blank("fill_time_unknown")
    if fill_price is None or fill_price <= 0:
        return blank("fill_price_unknown")
    session = session_of(market, fill_at)
    if not isinstance(session, Session):
        return blank(session)
    start = ceil_minute(fill_at)
    bars = sorted(
        (bar for bar in data.bars if bar.received_at <= evaluated_at),
        key=lambda bar: bar.start,
    )
    present = {bar.start for bar in bars}
    results = []
    for name, length in HORIZON_LENGTHS:
        end = session.end if length is None else fill_at + length
        auction = session.auction_at if length is None else None

        def result(status, reason=None, *, measured=None, name=name, end=end):
            close, change, adverse = measured or (None, None, None)
            return Horizon(
                horizon=name,
                status=status,
                ends_at=end,
                price=close,
                return_pct=change,
                mae_pct=adverse,
                reason=reason,
            )

        if end > session.end:
            results.append(result("unavailable", "window_crosses_session_end"))
            continue
        ready = end if auction is None else auction + _ONE_MINUTE
        if evaluated_at < ready:
            results.append(result("pending", "horizon_not_closed"))
            continue
        if data.unavailable is not None:
            results.append(result("unavailable", data.unavailable))
            continue
        if market == "upbit":
            floor = end.replace(second=0, microsecond=0)
            if data.covered_until is None or data.covered_until < floor:
                results.append(result("unavailable", "collection_coverage_unproven"))
                continue
        elif not _complete(session, start, end, present):
            results.append(result("unavailable", "missing_bars"))
            continue
        window = [
            bar
            for bar in bars
            if bar.start >= start and bar.start + _ONE_MINUTE <= end and bar.volume > 0
        ]
        if auction is not None:
            closing = [bar for bar in bars if bar.start == auction and bar.volume > 0]
            if not closing:
                results.append(result("unavailable", "closing_auction_bar_missing"))
                continue
            window.append(closing[0])
        if not window:
            results.append(result("unavailable", "no_trades_in_window"))
            continue
        results.append(result("closed", measured=_measure(side, fill_price, window)))
    return results
