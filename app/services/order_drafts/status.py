"""hk 8577 — derived draft status and touch rules (pure; stored data only).

Nothing here reads a database, a broker or a quote: the caller passes the stored
prices and the clock. Only the exchange calendar is consulted.

The status decision table is the docstring of :func:`derive_status`.

Freshness: while the draft's session is open, the newest closed 1m bar of that
session, closed at most 15 minutes ago (``crypto_24h`` is always open). Before
today's open, the settled daily close of the previous trading session. A
``session_closed`` row carries the latest settled daily close as context only.

``distance_bp`` is the gap to ``limit_price`` (to ``stop_price`` for a sell that
names only a stop), in basis points of that level, rounded away from zero at
four decimals so a price outside never reads as zero.

Touch: a version was touched when a stored 1m bar that lies wholly inside its
lifetime reached its ``limit_price`` (buy: low <= limit; sell: high >= limit).
The lifetime runs from ``created_at`` to the earliest of ``valid_until``, a
closing event and now. A version with a submission event is never
``touched_not_bought``.

Otherwise "not touched" is a claim only when every whole session minute of the
lifetime is stored (:func:`touch_coverage_reason`); without that proof it is
unknown. The continuity rule is ``level_plans.continuity``.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_UP, Context, Decimal
from typing import Final, Literal
from zoneinfo import ZoneInfo

from app.services.level_plans.continuity import (
    first_missing_minute,
    session_windows,
)
from app.services.market_events.session_calendar import (
    Market,
    regular_session_bounds,
    trading_session_status,
)

STATUSES: Final[tuple[str, ...]] = ("today_possible", "price_wait", "data_missing")
STATUS_REASONS: Final[tuple[str, ...]] = (
    "price_within_limit",
    "price_outside_limit",
    "session_closed",
    "no_price",
    "price_stale",
    "calendar_unknown",
    "no_limit_price",
)
#: Why ``touched_not_bought`` is unknown.
TOUCH_REASONS: Final[tuple[str, ...]] = (
    "no_stored_bars",
    "coverage_gap",
    "session_not_started",
)
FRESH_FOR: Final = timedelta(minutes=15)
ONE_MINUTE: Final = timedelta(minutes=1)
#: Event kinds that mean the version was sent. hk 8544 adds ``chosen``.
SUBMISSION_EVENT_KINDS: Final[frozenset[str]] = frozenset({"chosen"})

Phase = Literal[
    "before_open", "open", "hours_unknown", "ended", "not_trading_day", "unknown"
]

KST: Final = ZoneInfo("Asia/Seoul")
ET: Final = ZoneInfo("America/New_York")

#: NXT continuous trading, KST (the stored ``NXT_PRE``/``NXT_POST`` windows).
_NXT_WINDOWS: Final[dict[str, tuple[time, time]]] = {
    "nxt_pre": (time(8, 0), time(8, 50)),
    "nxt_after": (time(15, 40), time(20, 0)),
}
_KR_SESSIONS: Final = frozenset({"krx_regular", *_NXT_WINDOWS})
_US_SESSIONS: Final = frozenset({"us_pre", "us_regular", "us_post"})
_US_PRE_OPEN: Final = time(4, 0)
_US_POST_CLOSE: Final = time(20, 0)
_US_EARLY_POST_CLOSE: Final = time(17, 0)
_US_REGULAR_CLOSE: Final = time(16, 0)
_LOOKBACK_DAYS: Final = 15
_BP: Final = Decimal("0.0001")


@dataclass(frozen=True, slots=True)
class SessionState:
    """Where ``now`` stands against the draft's session of today."""

    phase: Phase
    start: datetime | None = None
    #: Set before today's open: the session whose daily close is current.
    previous_day: date | None = None


@dataclass(frozen=True, slots=True)
class PriceEvidence:
    price: Decimal
    #: Market time of the price: the 1m bar's end, or the daily session close.
    observed_at: datetime
    #: When we first received the row; ``None`` means it cannot be proven.
    received_at: datetime | None
    source: str
    #: Daily prices only: the session the close belongs to.
    session_date: date | None = None


@dataclass(frozen=True, slots=True)
class DraftStatus:
    status: str
    reason: str
    evidence: PriceEvidence | None = None
    distance_bp: str | None = None


@dataclass(frozen=True, slots=True)
class TouchBar:
    start: datetime
    low: Decimal
    high: Decimal


def _at(day: date, clock: time, zone: ZoneInfo) -> datetime:
    return datetime.combine(day, clock, tzinfo=zone).astimezone(UTC)


def _previous_session(market: Market, day: date) -> date | None:
    """Last confirmed session before ``day``; never skips an unclassified day."""
    for offset in range(1, _LOOKBACK_DAYS + 1):
        candidate = day - timedelta(days=offset)
        status = trading_session_status(market, candidate)
        if status != "closed":
            return candidate if status == "open" else None
    return None


def _window(session: str, day: date) -> tuple[datetime, datetime] | None:
    if session in _NXT_WINDOWS:
        start, end = _NXT_WINDOWS[session]
        return _at(day, start, KST), _at(day, end, KST)
    market: Market = "kr" if session == "krx_regular" else "us"
    bounds = regular_session_bounds(market, day)
    if bounds is None:
        return None
    opened, closed = (bound.astimezone(UTC) for bound in bounds)
    if session == "us_pre":
        return _at(day, _US_PRE_OPEN, ET), opened
    if session == "us_post":
        early = closed.astimezone(ET).time() < _US_REGULAR_CLOSE
        return closed, _at(day, _US_EARLY_POST_CLOSE if early else _US_POST_CLOSE, ET)
    return opened, closed


def session_state(session: str, now: datetime) -> SessionState:
    """Classify the draft session at ``now``; unclassifiable is ``unknown``."""
    if session == "crypto_24h":
        return SessionState("open")
    if session == "us_day":
        # The day market of ET date D runs somewhere between D-1 20:00 and
        # D 04:00; the broker calendar that fixes its hours is not stored.
        local = now.astimezone(ET)
        day = local.date() + timedelta(days=int(local.time() >= _US_POST_CLOSE))
        status = trading_session_status("us", day)
        if status != "open":
            return SessionState("not_trading_day" if status == "closed" else "unknown")
        if now >= _at(day, _US_PRE_OPEN, ET):
            return SessionState("ended")
        return SessionState("hours_unknown")
    if session in _KR_SESSIONS:
        market: Market = "kr"
        day = now.astimezone(KST).date()
    elif session in _US_SESSIONS:
        market = "us"
        day = now.astimezone(ET).date()
    else:
        return SessionState("unknown")
    status = trading_session_status(market, day)
    if status != "open":
        return SessionState("not_trading_day" if status == "closed" else "unknown")
    window = _window(session, day)
    if window is None:
        return SessionState("unknown")
    start, end = window
    if now < start:
        return SessionState("before_open", start, _previous_session(market, day))
    return SessionState("open" if now < end else "ended", start)


def _distance_bp(price: Decimal, level: Decimal) -> str:
    context = Context(prec=60)
    gap = context.divide(context.multiply(abs(price - level), Decimal(10000)), level)
    return decimal_text(gap.quantize(_BP, rounding=ROUND_UP, context=context))


def decimal_text(value: Decimal) -> str:
    """Exact plain notation without padding zeros."""
    return format(value.normalize(Context(prec=100)), "f")


def derive_status(
    *,
    side: str,
    limit_price: Decimal | None,
    stop_price: Decimal | None,
    valid_until: datetime,
    state: SessionState,
    intraday: PriceEvidence | None,
    daily: PriceEvidence | None,
    now: datetime,
) -> DraftStatus:
    """Status of one open draft version — the first matching row wins:

    | condition | status | status_reason |
    |---|---|---|
    | the calendar cannot classify today for the draft's session | ``data_missing`` | ``calendar_unknown`` |
    | not a trading day, today's session has ended, or ``valid_until`` is at or before today's session start | ``price_wait`` | ``session_closed`` |
    | before today's open and the previous session cannot be classified | ``data_missing`` | ``calendar_unknown`` |
    | ``us_day`` inside its outer bounds (its hours are not stored) without a fresh ``US_DAY`` bar | ``data_missing`` | ``calendar_unknown`` |
    | no usable stored price (none, or its receipt time is unknown) | ``data_missing`` | ``no_price`` |
    | the stored price is older than its freshness rule | ``data_missing`` | ``price_stale`` |
    | the draft names no price to compare (a buy without ``limit_price``; a sell with neither ``limit_price`` nor ``stop_price``) | ``data_missing`` | ``no_limit_price`` |
    | buy: price <= ``limit_price``; sell: price >= ``limit_price`` or price <= ``stop_price`` | ``today_possible`` | ``price_within_limit`` |
    | otherwise | ``price_wait`` | ``price_outside_limit`` (+ ``distance_bp``) |
    """
    if state.phase == "unknown":
        return DraftStatus("data_missing", "calendar_unknown")
    if state.phase in ("not_trading_day", "ended") or (
        state.phase == "before_open"
        and state.start is not None
        and valid_until <= state.start
    ):
        return DraftStatus("price_wait", "session_closed", daily)

    if state.phase == "before_open":
        if state.previous_day is None:
            return DraftStatus("data_missing", "calendar_unknown")
        evidence = daily
    else:
        evidence = intraday
    if evidence is None or evidence.received_at is None:
        reason = "calendar_unknown" if state.phase == "hours_unknown" else "no_price"
        return DraftStatus("data_missing", reason)
    if state.phase == "before_open":
        stale = (
            evidence.session_date is None or evidence.session_date < state.previous_day
        )
    else:
        stale = now - evidence.observed_at > FRESH_FOR
    if stale:
        reason = "calendar_unknown" if state.phase == "hours_unknown" else "price_stale"
        return DraftStatus("data_missing", reason, evidence)

    if limit_price is None and (side == "buy" or stop_price is None):
        return DraftStatus("data_missing", "no_limit_price", evidence)
    price = evidence.price
    if side == "buy":
        within = price <= limit_price
    else:
        within = (limit_price is not None and price >= limit_price) or (
            stop_price is not None and price <= stop_price
        )
    if within:
        return DraftStatus("today_possible", "price_within_limit", evidence)
    level = limit_price if limit_price is not None else stop_price
    return DraftStatus(
        "price_wait", "price_outside_limit", evidence, _distance_bp(price, level)
    )


def lifetime(
    *,
    created_at: datetime,
    valid_until: datetime,
    closed_at: Iterable[datetime],
    now: datetime,
) -> tuple[datetime, datetime]:
    """``[start, end]`` in which one version was a live candidate."""
    return created_at, min(valid_until, now, *closed_at)


def first_touch(
    bars: Iterable[TouchBar],
    *,
    side: str,
    limit_price: Decimal,
    start: datetime,
    end: datetime,
) -> datetime | None:
    """Start of the first bar wholly inside the lifetime that reached the limit."""
    touched = [
        bar.start
        for bar in bars
        if bar.start >= start
        and bar.start + ONE_MINUTE <= end
        and (bar.low <= limit_price if side == "buy" else bar.high >= limit_price)
    ]
    return min(touched, default=None)


def _required_minutes(
    session: str, start: datetime, end: datetime
) -> list[tuple[datetime, datetime]] | None:
    """Parts of ``[start, end)`` in which every minute must be stored.

    ``None`` when the hours cannot be established: ``us_day`` (not stored) or a
    date the calendar cannot classify.
    """
    if session == "crypto_24h":
        return [(start, end)]
    if session in _KR_SESSIONS:
        market, zone = "kr", KST
    elif session in _US_SESSIONS:
        market, zone = "us", ET
    else:
        return None
    required: list[tuple[datetime, datetime]] = []
    day = start.astimezone(zone).date()
    while day <= end.astimezone(zone).date():
        status = trading_session_status(market, day)
        if status != "closed":
            if status != "open":
                return None
            if session == "krx_regular":
                # Continuous trading only: the closing auction has no minutes.
                windows = session_windows("kr", day)
            else:
                window = _window(session, day)
                windows = None if window is None else (window,)
            if windows is None:
                return None
            for opens, closes in windows:
                first, last = max(opens, start), min(closes, end)
                if first + ONE_MINUTE <= last:
                    required.append((first, last))
        day += timedelta(days=1)
    return required


def touch_coverage_reason(
    session: str,
    stored: Collection[datetime],
    *,
    start: datetime,
    end: datetime,
) -> str | None:
    """``None`` when ``stored`` minute starts prove the lifetime ``[start, end]``.

    Otherwise one of :data:`TOUCH_REASONS`. ``session_not_started``: no whole
    minute of the draft's session lies in the lifetime, so nothing was observed.
    """
    first = start.replace(second=0, microsecond=0)
    if first < start:
        first += ONE_MINUTE
    if first + ONE_MINUTE > end:
        return "session_not_started"
    unproven = "coverage_gap" if stored else "no_stored_bars"
    required = _required_minutes(session, first, end)
    if required is None:
        return unproven
    if not required:
        return "session_not_started"
    for opens, closes in required:
        if first_missing_minute(opens, closes, stored) is not None:
            return unproven
    return None
