"""Provisional scoring factors (hk 7856, hk 7900): data read for judgment, not yet validated.

Three sources that were verification-only now feed the buy and sell scores at
half weight until hk 7858 validates them over 20 stored sessions:

- ``rsi_5m``: the 5-minute RSI(14) of the latest closed bucket, computed at
  read time from the stored first-receipt minutes (hk 8713; the hk 7790
  observation table is no longer read). KR only. Only that bucket decides:
  if a minute of it was received at/after the cutoff, or it cannot be
  confirmed before the cutoff, the factor is unused (``time_unproven``), never
  filled from an earlier bucket.
- ``sector_strength``: the symbol's industry strength from the hk 7325 view,
  computed from bars stored and settled strictly before the cutoff. A market
  that fails the coverage gate yields no value at all.
- ``event_direction``: the hk 7859 point-in-time event direction (Toss AI ->
  analyst action -> earnings result). Missing is ``not_collected``; an explicit
  neutral is a used value 0.

- ``intraday_move`` (hk 7912): the move of the last closed 1-minute trade price
  against the previous settled daily close, so a build that rebuilds on new
  minute bars actually moves the score. KR uses the venue of the session the
  cutoff is in, US the listing exchange proven at the cutoff (else only the
  day-market venues answer), Upbit the 24-hour market. The USD-M futures market
  has no minute table here, so it stays ``not_applicable``.

Intraday investor flow uses point-in-time Toss rankings (hk 8116).

Every read is point in time: the cutoff must be strictly after both the
observation instant and its storage instant. Each reader also reports, per
symbol it could not answer for, one reason from the closed set
``UNUSED_REASONS`` so every scored row can say why a provisional factor did
not count.
"""

from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, tzinfo
from decimal import Decimal, InvalidOperation
from typing import Any, Literal
from zoneinfo import ZoneInfo

from sqlalchemy import bindparam, text
from sqlalchemy.exc import DBAPIError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.candidate_scoring.event_direction import (
    SOURCE_BENZINGA_ANALYST,
    SOURCE_BENZINGA_INSIGHT,
    SOURCE_NAVER_ANALYST,
    SOURCE_TOSS_AI,
    event_direction,
)
from app.services.candidate_scoring.investor_flow import SOURCE as INVESTOR_FLOW_SOURCE
from app.services.candidate_scoring.investor_flow import read_investor_flow
from app.services.candidate_scoring.policy import MARKETS
from app.services.candidate_scoring.price_factors import Bar
from app.services.candidate_scoring.ranking import Observation
from app.services.collection_usage import record_collection_reader_hits
from app.services.market_events.session_calendar import (
    is_trading_session,
    previous_trading_session,
    regular_session_bounds,
)
from app.services.research_candles.rsi_5m import (
    BUCKET_WIDTH,
    GRACE,
    ResearchMinute,
    observe_day,
    read_minutes,
    read_symbols_with_minutes_between,
)
from app.services.research_candles.session_segment import (
    KIS_DAY_VENUE,
    TOSS_US_VENUE,
    UNKNOWN,
    US_DAY,
    session_segment_of,
    us_session_date,
)

KST = ZoneInfo("Asia/Seoul")
ET = ZoneInfo("America/New_York")
RSI_5M_SOURCE = "candidate_scoring.rsi_5m"
SECTOR_SOURCE = "invest_sector_strength"
EVENT_DIRECTION_SOURCE = "candidate_scoring.event_direction"
INTRADAY_MOVE_SOURCE = "candidate_scoring.intraday_move"
CHART_PATTERN_SOURCE = "candidate_scoring.chart_pattern"
FACTOR_SOURCES: dict[str, str] = {
    "chart_pattern": CHART_PATTERN_SOURCE,
    "rsi_5m": RSI_5M_SOURCE,
    "sector_strength": SECTOR_SOURCE,
    "event_direction": EVENT_DIRECTION_SOURCE,
    "intraday_move": INTRADAY_MOVE_SOURCE,
    "intraday_investor_flow": INVESTOR_FLOW_SOURCE,
}
FACTOR_MARKETS: dict[str, frozenset[str]] = {
    "chart_pattern": frozenset(MARKETS),
    "rsi_5m": frozenset({"kr"}),
    "sector_strength": frozenset({"kr", "us"}),
    "event_direction": frozenset({"kr", "us"}),
    "intraday_move": frozenset({"kr", "us", "upbit"}),
    "intraday_investor_flow": frozenset({"kr"}),
}

# Why a provisional factor did not count on one scored row (hk 7900).
UnusedReason = Literal["not_collected", "time_unproven", "stale", "not_applicable"]
UNUSED_REASONS: tuple[UnusedReason, ...] = (
    "not_collected",
    "time_unproven",
    "stale",
    "not_applicable",
)
# Board label for a provisional factor that entered the score.
USED_LABEL = "점수 반영 · 미검증"

# event_direction source -> the label stored on the row.
EVENT_DIRECTION_LABELS: dict[str, str] = {
    SOURCE_TOSS_AI: "toss_ai",
    SOURCE_BENZINGA_ANALYST: "analyst_action",
    SOURCE_BENZINGA_INSIGHT: "analyst_action",
    SOURCE_NAVER_ANALYST: "analyst_action",
}

_UNDEFINED_TABLE = "42P01"
# Minutes older than this are not probed for the stale verdict; a symbol
# without any is not collected.
RSI_5M_LOOKBACK = timedelta(days=14)
# A sector view whose latest settled session ended longer than this before the
# cutoff is stale: a broken bar sync must not keep an old ranking in the score.
SECTOR_MAX_AGE = timedelta(days=7)

# hk 7912: a minute bar is closed once its window and the writer's 10-second
# lag have passed; a trade older than INTRADAY_MAX_AGE is not the current move.
MINUTE_CLOSE_LAG = timedelta(minutes=1, seconds=10)
INTRADAY_MAX_AGE = timedelta(minutes=15)
#: Listing-exchange venues of ``public.us_candles_1m`` (KIS windows).
US_EXCHANGE_VENUES: tuple[str, ...] = ("NASD", "NYSE", "AMEX")
#: The day-market venues, read only under a ``US_DAY`` label (hk 6322/hk 7037).
US_DAY_VENUES: tuple[str, ...] = (TOSS_US_VENUE, KIS_DAY_VENUE)
_KR_MINUTE_VENUES: tuple[str, ...] = ("KRX", "NTX")
#: Marker of a row whose ``retrieved_at`` is not a first receipt (hk 6145).
_NOT_FIRST_RECEIPT = (
    "b.batch_id NOT ILIKE '%backfill%' AND b.batch_id NOT ILIKE 'promote-%'"
)

# --- intraday_move (hk 7912) ---------------------------------------------

_KR_MINUTES = text(
    f"""
    SELECT b.symbol, b.time AS start, b.venue, b.close, b.volume,
           b.retrieved_at, r.close AS revised_close,
           r.volume AS revised_volume, r.revised_at
      FROM public.kr_candles_1m_evidence AS b
      LEFT JOIN public.kr_auction_minute_revisions AS r
             ON r.time_utc = b.time AND r.symbol = b.symbol
            AND r.venue = b.venue
     WHERE b.symbol IN :symbols AND b.venue = :venue
       AND b.time >= :lo AND b.time < :hi
       AND {_NOT_FIRST_RECEIPT}
    """
).bindparams(bindparam("symbols", expanding=True))
_US_MINUTES = text(
    f"""
    SELECT b.symbol, b.time AS start, b.exchange AS venue, b.close, b.volume,
           b.retrieved_at, NULL::numeric AS revised_close,
           NULL::numeric AS revised_volume, NULL::timestamptz AS revised_at
      FROM public.us_candles_1m_evidence AS b
     WHERE b.symbol IN :symbols AND b.session_segment = ANY(:segments)
       AND b.time >= :lo AND b.time < :hi
       AND {_NOT_FIRST_RECEIPT}
    """
).bindparams(bindparam("symbols", expanding=True))
_UPBIT_MINUTES = text("""
    SELECT i.venue_symbol AS symbol, c.time AS start, i.venue, c.close,
           c.base_volume AS volume,
           -- The later of the page receipt and the write is the first moment
           -- the value existed for us; a row written after the cutoff stays
           -- visible so it reads as time_unproven, not as an absent bar.
           greatest(c.ingested_at, coalesce(c.source_event_at, c.ingested_at))
               AS retrieved_at,
           NULL::numeric AS revised_close, NULL::numeric AS revised_volume,
           NULL::timestamptz AS revised_at
      FROM public.crypto_candles_1m AS c
      JOIN public.crypto_instruments AS i ON i.id = c.instrument_id
     WHERE i.venue = 'upbit' AND i.product = 'spot' AND i.quote_asset = 'KRW'
       AND i.venue_symbol IN :symbols AND c.is_closed
       AND c.time >= :lo AND c.time < :hi
""").bindparams(bindparam("symbols", expanding=True))

_MINUTE_COLLECTIONS = {
    "kr": "kr_candles_1m",
    "us": "us_candles_1m",
    "upbit": "crypto_candles_1m",
}

# A trade bar (volume > 0) of the cutoff's own session that was already received
# proves the symbol is collected; without one the factor is `not_collected`, not
# `stale`. Like the Upbit probe, the receipt must precede the cutoff: a row
# first stored after it cannot establish that a trade was already known, so a
# rebuilt cutoff does not read a late first bar as stale coverage.
_TRADE_BARS_KR = text(
    f"""
    SELECT DISTINCT b.symbol, b.venue
      FROM public.kr_candles_1m_evidence AS b
     WHERE b.symbol IN :symbols AND b.venue = :venue
       AND b.session_date_kst = :day AND b.time < :cutoff
       AND b.volume > 0 AND b.retrieved_at < :cutoff AND {_NOT_FIRST_RECEIPT}
    """
).bindparams(bindparam("symbols", expanding=True))
_TRADE_BARS_US = text(
    f"""
    SELECT DISTINCT b.symbol, b.exchange AS venue
      FROM public.us_candles_1m_evidence AS b
     WHERE b.symbol IN :symbols AND b.session_segment = ANY(:segments)
       AND b.session_date = :day AND b.time < :cutoff AND b.volume > 0
       AND b.retrieved_at < :cutoff AND {_NOT_FIRST_RECEIPT}
    """
).bindparams(bindparam("symbols", expanding=True))
_TRADE_BARS_UPBIT = text("""
    -- Stale coverage must itself be proven available before the cutoff: a row
    -- first written after it cannot establish that a trade was already known.
    SELECT DISTINCT i.venue_symbol AS symbol, i.venue
      FROM public.crypto_candles_1m AS c
      JOIN public.crypto_instruments AS i ON i.id = c.instrument_id
     WHERE i.venue = 'upbit' AND i.product = 'spot' AND i.quote_asset = 'KRW'
       AND i.venue_symbol IN :symbols AND c.is_closed AND c.base_volume > 0
       AND c.time >= :lo AND c.time < :cutoff AND c.ingested_at < :cutoff
       AND coalesce(c.source_event_at, c.ingested_at) < :cutoff
""").bindparams(bindparam("symbols", expanding=True))

# The source's first stored session, the baseline hk 7858 validates against.
# Market-wide and under the same eligible-receipt rules as the price read: a
# board's candidate rotation must not move it, and a promote/backfill row is
# never the source's start. The session date never decreases as ``time`` grows,
# so the earliest eligible row by ``time`` carries the same value as min() over
# the session dates, and the ordered LIMIT 1 reads one index entry instead of
# scanning every eligible row of the minute table (a per-run min() over the US
# table read gigabytes from disk on every scoring run).
_FIRST_KR_MINUTE = text(f"""
    SELECT b.session_date_kst FROM public.kr_candles_1m_evidence AS b
     WHERE b.retrieved_at < :cutoff AND {_NOT_FIRST_RECEIPT}
     ORDER BY b.time
     LIMIT 1
""")
_FIRST_US_MINUTE = text(f"""
    SELECT b.session_date FROM public.us_candles_1m_evidence AS b
     WHERE b.retrieved_at < :cutoff AND {_NOT_FIRST_RECEIPT}
     ORDER BY b.time
     LIMIT 1
""")
_FIRST_UPBIT_MINUTE = text("""
    SELECT (
        SELECT c.time
        FROM public.crypto_candles_1m AS c
        WHERE c.ingested_at < :cutoff
          AND coalesce(c.source_event_at, c.ingested_at) < :cutoff
          -- Keep the lookup a filter on the ordered candle scan.
          AND (
              SELECT true FROM public.crypto_instruments AS i
              WHERE i.id = c.instrument_id
                AND i.venue = 'upbit' AND i.product = 'spot' AND i.quote_asset = 'KRW'
          )
        ORDER BY c.time
        LIMIT 1
    )
""")
_KR_OFFICIAL_CLOSES = text("""
    SELECT symbol, close_price FROM public.krx_official_daily
     WHERE symbol IN :symbols AND session_date = :day
       AND first_received_at < :cutoff
""").bindparams(bindparam("symbols", expanding=True))
# The listing exchange proven at the cutoff: the row existed and was last
# written before it, so a later transfer or delisting cannot rewrite history.
_US_LISTING = text("""
    SELECT symbol, exchange FROM public.us_symbol_universe
     WHERE symbol IN :symbols AND is_active
       AND created_at < :cutoff AND updated_at < :cutoff
""").bindparams(bindparam("symbols", expanding=True))


def inapplicable_factors(market: str) -> set[str]:
    """Factor names that cannot answer for ``market``."""
    return {name for name, markets in FACTOR_MARKETS.items() if market not in markets}


def _undefined_table(exc: DBAPIError) -> bool:
    original = exc.orig
    return _UNDEFINED_TABLE in {
        getattr(original, "sqlstate", None),
        getattr(original, "pgcode", None),
    }


def _rsi_value(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        score = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not score.is_finite() or not 0 <= score <= 100:
        return None
    return score


def _bucket_start(moment: datetime) -> datetime:
    return moment.replace(minute=moment.minute // 5 * 5, second=0, microsecond=0)


def rsi_5m_decisions(
    minutes: Sequence[ResearchMinute],
    cutoff: datetime,
    earlier: Collection[str] = (),
) -> tuple[dict[str, Observation], dict[str, UnusedReason]]:
    """Per symbol: the latest closed bucket's RSI at ``cutoff``, or why not.

    ``minutes`` are the stored first-receipt minutes of the cutoff's KST
    session day that start before the cutoff, **whenever they were received**
    (a minute received after the cutoff must stay visible: it is what makes the
    bucket unproven). ``earlier`` names symbols that have minutes on earlier
    days. The RSI is :func:`observe_day` evaluated as of the cutoff on the
    minutes received strictly before it, i.e. what a recorder running at the
    cutoff would have stored.

    The deciding bucket is the latest one that closed strictly before the
    cutoff (``start + 5 minutes < cutoff``), judged on every stored minute so an
    unproven latest bucket never lets an earlier one answer. Only it decides:

    - a minute of it was received at/after the cutoff, or it cannot yet be
      confirmed (fewer than five minutes before the grace period ended), or
      its confirmation instant is not before the cutoff -> ``time_unproven``;
    - it is not on the cutoff's KST session day -> ``stale``;
    - the first admissible venue (KRX before NTX) has no RSI for it (fewer than
      the Wilder warm-up buckets, or an undefined RSI) -> ``not_collected``.

    A symbol with no closed bucket and no earlier minute gets no entry; callers
    report it as ``not_collected``. The value is available from the moment its
    inputs were complete: the latest receipt of the Wilder prefix, and for a
    bucket confirmed by grace the end of that grace period.
    """
    day = cutoff.astimezone(KST).date()
    latest: dict[str, datetime] = {}
    closed: dict[tuple[str, str, datetime], list[ResearchMinute]] = defaultdict(list)
    for minute in minutes:
        start = _bucket_start(minute.time_utc)
        if start + BUCKET_WIDTH >= cutoff:
            continue
        closed[minute.symbol, minute.venue, start].append(minute)
        latest[minute.symbol] = max(start, latest.get(minute.symbol, start))
    received = [minute for minute in minutes if minute.retrieved_at < cutoff]
    confirmed = {
        (row.symbol, row.venue, row.bucket_start): row
        for row in observe_day(received, as_of=cutoff)
    }
    venues: dict[tuple[str, datetime], list[str]] = defaultdict(list)
    for symbol, venue, start in closed:
        venues[symbol, start].append(venue)

    observations: dict[str, Observation] = {}
    reasons: dict[str, UnusedReason] = {}
    for symbol, start in latest.items():
        if start.astimezone(KST).date() != day:
            reasons[symbol] = "stale"
            continue
        admitted = []
        for venue in sorted(venues[symbol, start]):
            rows = closed[symbol, venue, start]
            row = confirmed.get((symbol, venue, start))
            if row is None or any(item.retrieved_at >= cutoff for item in rows):
                continue
            available = row.first_received_at
            if len(rows) < 5:
                available = max(available, start + BUCKET_WIDTH + GRACE)
            if available < cutoff:
                admitted.append((venue, row, available))
        if not admitted:
            reasons[symbol] = "time_unproven"
            continue
        venue, row, available = admitted[0]
        score = _rsi_value(row.rsi)
        if score is None:
            reasons[symbol] = "not_collected"
            continue
        observations[symbol] = Observation(score, start, available, f"rsi_5m:{venue}")
    for symbol in earlier:
        if symbol not in latest:
            reasons[symbol] = "stale"
    return observations, reasons


def _symbol_states(
    symbols: Sequence[str],
    used: Mapping[str, str | None],
    reasons: Mapping[str, UnusedReason],
    default: UnusedReason = "not_collected",
) -> dict[str, dict[str, Any]]:
    """Per-symbol reader verdict: a source label if used, else one reason."""
    states: dict[str, dict[str, Any]] = {}
    for symbol in symbols:
        if symbol in used:
            states[symbol] = {"reason": None, "source": used[symbol]}
        else:
            states[symbol] = {"reason": reasons.get(symbol, default), "source": None}
    return states


async def _read_rsi_5m(
    db: AsyncSession, cutoff: datetime, symbols: Sequence[str]
) -> tuple[dict[str, Observation], dict[str, UnusedReason], date | None, int]:
    await record_collection_reader_hits("kr_candles_1m", kind="strategy")
    day = cutoff.astimezone(KST).date()
    names = sorted(symbols)
    minutes = await read_minutes(db, day, names, cutoff) if names else []
    closed = {
        minute.symbol
        for minute in minutes
        if _bucket_start(minute.time_utc) + BUCKET_WIDTH < cutoff
    }
    day_start = datetime(day.year, day.month, day.day, tzinfo=KST)
    earlier = await read_symbols_with_minutes_between(
        db,
        [symbol for symbol in names if symbol not in closed],
        cutoff - RSI_5M_LOOKBACK,
        day_start,
        cutoff,
    )
    first = await _first_minute_session(db, "kr", cutoff)
    observations, reasons = rsi_5m_decisions(minutes, cutoff, earlier)
    loaded = len({minute.symbol for minute in minutes} | earlier)
    return observations, reasons, first, loaded


def _sector_unused_reason(state: str, reason: str | None) -> UnusedReason:
    # Without a session calendar the settlement of a bar cannot be proven
    # before the cutoff; every other gate means no value was collected.
    if reason == "session_calendar_unavailable":
        return "time_unproven"
    return "not_collected"


async def _add_sector_strength(
    db: AsyncSession,
    market: str,
    cutoff: datetime,
    values: dict[str, dict[str, Observation]],
) -> dict[str, Any]:
    from app.services.invest_sector_strength import sector_strength_at

    snapshot = await sector_strength_at(db, market, known_at=cutoff)
    applied: dict[str, str | None] = {}
    reasons: dict[str, UnusedReason] = {}
    event_at = snapshot.event_at
    if event_at is None:
        reasons = dict.fromkeys(
            values, _sector_unused_reason(snapshot.state, snapshot.reason)
        )
    elif cutoff - event_at > SECTOR_MAX_AGE:
        reasons = dict.fromkeys(values, "stale")
    else:
        for symbol, symbol_values in values.items():
            point = snapshot.points.get(symbol)
            if point is None:
                continue
            source = f"invest_sector_strength:{point.sector_key}"
            symbol_values["sector_strength"] = Observation(
                point.score, event_at, point.observed_at, source
            )
            applied[symbol] = source
    first = snapshot.first_stored_session
    return {
        "source": SECTOR_SOURCE,
        "source_state": "wired" if snapshot.state == "ready" else "unavailable",
        "first_stored_session": first,
        "first_stored_session_reason": None
        if first is not None
        else "no_stored_session",
        "covered_symbols": len(applied),
        "loaded": len(values.keys() & snapshot.loaded_symbols),
        "usable_before_cutoff": len(applied),
        "source_reason": snapshot.reason,
        "symbols": _symbol_states(sorted(values), applied, reasons),
    }


async def _add_rsi_5m(
    db: AsyncSession,
    cutoff: datetime,
    values: dict[str, dict[str, Observation]],
) -> dict[str, Any]:
    observations, reasons, first, loaded = await _read_rsi_5m(
        db, cutoff, sorted(values)
    )
    applied: dict[str, str | None] = {}
    for symbol, observation in observations.items():
        if symbol not in values:
            continue
        values[symbol]["rsi_5m"] = observation
        applied[symbol] = observation.source
    return {
        "source": RSI_5M_SOURCE,
        "source_state": "wired",
        "first_stored_session": first,
        "first_stored_session_reason": None
        if first is not None
        else "no_stored_session",
        "covered_symbols": len(applied),
        "loaded": loaded,
        "usable_before_cutoff": len(applied),
        "source_reason": None if observations else "no_stored_session",
        "symbols": _symbol_states(sorted(values), applied, reasons),
    }


# --- intraday_move --------------------------------------------------------


@dataclass(frozen=True, slots=True)
class MinuteWindow:
    """Stored minute rows one cutoff may read, already scoped to its session.

    ``venue`` is the single venue of a KR session (``None`` lets every venue
    through, filtered per symbol) and ``segments`` the accepted stored session
    labels (``None`` accepts any label: the Upbit market is always open).
    ``day`` is the market's session date, used by the "collected today" probe.
    """

    venue: str | None
    segments: frozenset[str] | None
    day: date


@dataclass(frozen=True, slots=True)
class MinutePrice:
    """One symbol's latest admissible 1-minute trade price at the cutoff."""

    close: Decimal
    start: datetime
    received_at: datetime
    venue: str


def _session_day(market: str, cutoff: datetime) -> date:
    if market == "kr":
        return cutoff.astimezone(KST).date()
    if market == "us":
        return us_session_date(cutoff)
    return cutoff.astimezone(UTC).date()


def minute_window(market: str, cutoff: datetime) -> MinuteWindow | None:
    """The session ``cutoff`` falls in, or ``None`` when nothing is trading.

    KR takes the venue of the session (``KRX`` whenever a KRX window holds the
    cutoff, ``NTX`` in the NXT pre-market and in the 15:40-16:00 stretch the
    KRX has no continuous session). US takes its label from the KIS windows;
    outside them only the day market can still be trading, and a fresh
    ``US_DAY`` row is the evidence (this reader loads no market calendar).
    Upbit trades continuously.
    """
    if market not in ("kr", "us", "upbit") or cutoff.utcoffset() is None:
        return None
    if market == "kr":
        for venue in _KR_MINUTE_VENUES:
            label = session_segment_of("kr", venue, cutoff)
            if label != UNKNOWN:
                return MinuteWindow(
                    venue, frozenset({label}), _session_day(market, cutoff)
                )
        return None
    if market == "us":
        # The rolled ET trading day, not the civil date: a Sunday 21:00 ET
        # cutoff is already the Monday day market (20:00 ET rollover).
        day = _session_day(market, cutoff)
        if regular_session_bounds("us", day) is None:
            return None
        label = session_segment_of("us", US_EXCHANGE_VENUES[0], cutoff)
        if label == UNKNOWN:
            return MinuteWindow(None, frozenset({US_DAY}), day)
        # The day market can still be trading inside the pre-market window
        # (its documented ET 20:00-04:50 span), so its labelled rows stay
        # eligible; the venue order prefers the listing exchange.
        return MinuteWindow(None, frozenset({label, US_DAY}), day)
    return MinuteWindow(None, None, _session_day(market, cutoff))


def _decimal(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None


def _known_minute(
    row: Mapping[str, Any], cutoff: datetime
) -> tuple[Decimal | None, Decimal | None, datetime | None]:
    """``(close, volume, first receipt)`` of a minute row as known at the cutoff.

    A KRX auction revision (hk 6757) is used only when it was stored strictly
    before the cutoff; otherwise the original row is what was known then.
    """
    close = _decimal(row["close"])
    volume = _decimal(row["volume"])
    received = row["retrieved_at"]
    revised_at = row["revised_at"]
    if revised_at is not None and revised_at < cutoff:
        revised_close = _decimal(row["revised_close"])
        if revised_close is not None:
            close = revised_close
            volume = _decimal(row["revised_volume"])
            if received is None or revised_at > received:
                received = revised_at
    return close, volume, received


def minute_prices(
    rows: Sequence[Mapping[str, Any]],
    cutoff: datetime,
    *,
    venues: Mapping[str, tuple[str, ...] | None] | None = None,
) -> tuple[dict[str, MinutePrice], dict[str, UnusedReason]]:
    """Per symbol: the latest admissible closed 1-minute trade, or why not.

    A row counts when the bar closed (``start + 1 minute + 10 seconds <=
    cutoff``), it proves a trade (``volume > 0``: a zero-volume row is a carry,
    not a trade) and its first receipt is strictly before the cutoff. The
    newest closed bar decides only if it is admissible; when it was received
    at/after the cutoff the newest admissible bar answers instead, and with
    none the symbol is ``time_unproven`` rather than falling back further.

    ``venues`` restricts a symbol's rows to the venues that may answer for it
    **in preference order** (the US listing exchange before the day-market
    family); ``None`` accepts any. A symbol absent from the map keeps every
    row, so callers pass an explicit tuple whenever the venue is decided.
    """
    closed: dict[str, list[MinutePrice]] = {}
    for row in rows:
        symbol = row["symbol"]
        venue = row["venue"]
        allowed = None if venues is None else venues.get(symbol)
        if allowed is not None and venue not in allowed:
            continue
        start = row["start"]
        if start is None or start + MINUTE_CLOSE_LAG > cutoff:
            continue
        if cutoff - start > INTRADAY_MAX_AGE:
            # Older than the factor's freshness bound: the caller's session
            # probe says whether bars exist at all (stale) or none do.
            continue
        close, volume, received = _known_minute(row, cutoff)
        if close is None or not close.is_finite() or close <= 0:
            continue
        if volume is None or not volume.is_finite() or volume <= 0:
            continue
        if received is None or received < start:
            continue
        closed.setdefault(symbol, []).append(MinutePrice(close, start, received, venue))
    prices: dict[str, MinutePrice] = {}
    reasons: dict[str, UnusedReason] = {}
    for symbol, items in closed.items():
        admitted = [item for item in items if item.received_at < cutoff]
        if not admitted:
            reasons[symbol] = "time_unproven"
            continue
        order: tuple[str, ...] = () if venues is None else venues.get(symbol) or ()
        prices[symbol] = max(
            admitted,
            key=lambda item: (
                item.start,
                -order.index(item.venue) if item.venue in order else 0,
                item.venue,
            ),
        )
    return prices, reasons


def prior_settled_close(
    bars: Sequence[Bar], cutoff: datetime, market: str
) -> Bar | None:
    """The latest daily close settled and known strictly before the cutoff.

    US and Upbit take the last settled close below the cutoff, which is the
    previous session outside its own. KR resolves its session from the calendar
    instead (:func:`settled_close_on`): a missing synced bar must not silently
    widen the move's window.
    """
    latest: Bar | None = None
    for bar in bars:
        if (
            bar.event_at.utcoffset() is None
            or bar.first_observed_at.utcoffset() is None
        ):
            continue
        if bar.event_at >= cutoff or bar.first_observed_at >= cutoff:
            continue
        if not (bar.close.is_finite() and bar.close > 0):
            continue
        if latest is None or bar.event_at > latest.event_at:
            latest = bar
    return latest


def settled_close_on(bars: Sequence[Bar], day: date, cutoff: datetime) -> Bar | None:
    """The settled daily bar of exactly ``day``, known strictly before the cutoff."""
    for bar in bars:
        if (
            bar.event_at.utcoffset() is None
            or bar.first_observed_at.utcoffset() is None
        ):
            continue
        if bar.event_at.astimezone(KST).date() != day:
            continue
        if bar.event_at >= cutoff or bar.first_observed_at >= cutoff:
            continue
        if not (bar.close.is_finite() and bar.close > 0):
            continue
        return bar
    return None


def prior_settled_closes(
    bars: Mapping[str, Sequence[Bar]],
    symbols: Sequence[str],
    cutoff: datetime,
    market: str,
) -> dict[str, Bar]:
    """Per symbol the daily bar the move is measured from, where one is proven."""
    references: dict[str, Bar] = {}
    for symbol in symbols:
        bar = prior_settled_close(bars.get(symbol, ()), cutoff, market)
        if bar is not None:
            references[symbol] = bar
    return references


def reference_prices(references: Mapping[str, Bar]) -> dict[str, Decimal]:
    """Per symbol the move's denominator, or nothing when it is unproven."""
    return {symbol: bar.close for symbol, bar in references.items()}


def intraday_move_observations(
    prices: Mapping[str, MinutePrice],
    references: Mapping[str, Decimal],
) -> tuple[dict[str, Observation], dict[str, UnusedReason]]:
    """``(P_now / P_ref) - 1`` per symbol, or ``not_collected`` without a ref."""
    observations: dict[str, Observation] = {}
    reasons: dict[str, UnusedReason] = {}
    for symbol, price in prices.items():
        reference = references.get(symbol)
        if reference is None:
            reasons[symbol] = "not_collected"
            continue
        observations[symbol] = Observation(
            (price.close / reference) - 1,
            price.start,
            price.received_at,
            f"intraday_move:{price.venue}",
        )
    return observations, reasons


# The first eligible session per market, kept for this process with the cutoff it
# was found for. A later cutoff reuses it without a query: the source's first
# session is a fixed history, and a row stored later with an earlier session is
# not picked up until the process restarts. A value found for an earlier cutoff
# never replaces the kept one. A None is never kept: an absent source may appear
# later and must be asked again.
_FIRST_SESSION_KEPT: dict[str, tuple[datetime, date]] = {}


async def _first_minute_session(
    db: AsyncSession, market: str, cutoff: datetime
) -> date | None:
    """The source's first eligible stored session, market-wide.

    The value is kept in-process per market with the cutoff it was found for;
    a call whose cutoff is at or after that cutoff returns it without a query.
    """
    kept = _FIRST_SESSION_KEPT.get(market)
    if kept is not None and cutoff >= kept[0]:
        return kept[1]
    statement = {
        "kr": _FIRST_KR_MINUTE,
        "us": _FIRST_US_MINUTE,
        "upbit": _FIRST_UPBIT_MINUTE,
    }[market]
    first = (await db.execute(statement, {"cutoff": cutoff})).scalar()
    if first is None:
        return None
    session = first.astimezone(UTC).date() if isinstance(first, datetime) else first
    if kept is None:
        _FIRST_SESSION_KEPT[market] = (cutoff, session)
    return session


async def _official_closes(
    db: AsyncSession, day: date, symbols: Sequence[str], cutoff: datetime
) -> dict[str, Decimal]:
    """Official closes of one session received strictly before the cutoff."""
    params = {"symbols": sorted(symbols), "day": day, "cutoff": cutoff}
    rows = (await db.execute(_KR_OFFICIAL_CLOSES, params)).mappings().all()
    closes: dict[str, Decimal] = {}
    for row in rows:
        close = _decimal(row["close_price"])
        if close is not None:
            closes[row["symbol"]] = close
    return closes


async def _kr_references(
    db: AsyncSession,
    cutoff: datetime,
    symbols: Sequence[str],
    bars: Mapping[str, Sequence[Bar]],
) -> dict[str, Decimal]:
    """The previous KRX session's close, resolved from the calendar (hk 7624).

    The session is the last XKRX session strictly before the cutoff's KST date,
    independent of which synced daily bars exist: using an older synced bar
    would turn a multi-session return into an intraday move. Evidence for that
    one session is preferred in order -- the official daily close received
    before the cutoff, then the settled synced KRX bar of the same session.
    """
    day = previous_trading_session("kr", cutoff.astimezone(KST).date())
    if day is None:
        return {}
    official = await _official_closes(db, day, symbols, cutoff)
    prices: dict[str, Decimal] = {}
    for symbol in symbols:
        price = official.get(symbol)
        if price is None:
            bar = settled_close_on(bars.get(symbol, ()), day, cutoff)
            if bar is not None:
                price = bar.close
        if price is not None and price.is_finite() and price > 0:
            prices[symbol] = price
    return prices


async def _us_venues(
    db: AsyncSession,
    cutoff: datetime,
    symbols: Sequence[str],
    window: MinuteWindow,
) -> Mapping[str, tuple[str, ...]]:
    """Venues allowed for each symbol, the listing exchange first.

    The listing evidence is point in time: the universe row must have existed
    and been last written before the cutoff, so a later transfer or delisting
    cannot move a historical read, and an unproven listing never falls back to
    "any exchange". Day-market rows answer on their own stored ``US_DAY``
    label, after the listing family.
    """
    rows = (
        (await db.execute(_US_LISTING, {"symbols": sorted(symbols), "cutoff": cutoff}))
        .mappings()
        .all()
    )
    proven = {row["symbol"]: row["exchange"] for row in rows}
    return {
        symbol: (
            (proven[symbol], *US_DAY_VENUES) if symbol in proven else US_DAY_VENUES
        )
        for symbol in symbols
    }


async def _trade_bars_today(
    db: AsyncSession,
    market: str,
    cutoff: datetime,
    symbols: Sequence[str],
    window: MinuteWindow,
    venues: Mapping[str, tuple[str, ...]] | None,
) -> set[str]:
    """Symbols with a stored trade bar (volume > 0) for the cutoff's session.

    ``venues`` applies the same per-symbol venue rule as the price read: a bar
    another venue stored for this symbol proves nothing about this one.
    """
    if market == "kr":
        statement = _TRADE_BARS_KR
        params: dict[str, Any] = {"venue": window.venue, "day": window.day}
    elif market == "us":
        statement = _TRADE_BARS_US
        params = {"segments": sorted(window.segments or ()), "day": window.day}
    else:
        statement = _TRADE_BARS_UPBIT
        params = {"lo": datetime.combine(window.day, datetime.min.time(), UTC)}
    rows = (
        (
            await db.execute(
                statement, {**params, "symbols": sorted(symbols), "cutoff": cutoff}
            )
        )
        .mappings()
        .all()
    )
    return {
        row["symbol"]
        for row in rows
        if venues is None or row["venue"] in (venues.get(row["symbol"]) or ())
    }


async def _read_intraday(
    db: AsyncSession,
    market: str,
    cutoff: datetime,
    symbols: Sequence[str],
    window: MinuteWindow,
    bars: Mapping[str, Sequence[Bar]],
) -> tuple[dict[str, Observation], dict[str, UnusedReason], date | None]:
    collection = _MINUTE_COLLECTIONS.get(market)
    if collection is not None:
        await record_collection_reader_hits(collection, kind="strategy")
    first = await _first_minute_session(db, market, cutoff)
    denominators = (
        await _kr_references(db, cutoff, symbols, bars)
        if market == "kr"
        else reference_prices(prior_settled_closes(bars, symbols, cutoff, market))
    )
    params: dict[str, Any] = {
        "symbols": sorted(symbols),
        "lo": cutoff - INTRADAY_MAX_AGE,
        "hi": cutoff,
        "cutoff": cutoff,
    }
    venues: Mapping[str, tuple[str, ...]] | None = None
    if market == "kr":
        statement = _KR_MINUTES
        params["venue"] = window.venue
    elif market == "us":
        statement = _US_MINUTES
        params["segments"] = sorted(window.segments or ())
        venues = await _us_venues(db, cutoff, symbols, window)
    else:
        statement = _UPBIT_MINUTES
    rows = (await db.execute(statement, params)).mappings().all()
    prices, reasons = minute_prices(rows, cutoff, venues=venues)
    missing = [
        symbol for symbol in symbols if symbol not in prices and symbol not in reasons
    ]
    if missing:
        collected = await _trade_bars_today(db, market, cutoff, missing, window, venues)
        for symbol in missing:
            reasons[symbol] = "stale" if symbol in collected else "not_collected"
    observations, unresolved = intraday_move_observations(prices, denominators)
    reasons.update(unresolved)
    return observations, reasons, first


def event_direction_label(source: str | None) -> str | None:
    """Row label of an event_direction source: toss_ai, analyst_action, earnings_result."""
    if source is None:
        return None
    if source in EVENT_DIRECTION_LABELS:
        return EVENT_DIRECTION_LABELS[source]
    if source.endswith(":earnings"):
        return "earnings_result"
    return None


async def _add_event_direction(
    db: AsyncSession,
    market: str,
    cutoff: datetime,
    values: dict[str, dict[str, Observation]],
) -> dict[str, Any]:
    """Attach the event direction; a missing direction is ``not_collected``.

    An explicit neutral is a used value ``0``, never a missing one.
    """
    counts: dict[str, int] = {}
    directions = await event_direction(
        db, sorted(values), market, cutoff, toss_counts=counts
    )  # type: ignore[arg-type]
    applied: dict[str, str | None] = {}
    for symbol, item in directions.items():
        label = event_direction_label(item.source)
        if (
            symbol not in values
            or item.direction is None
            or item.observed_at is None
            or item.received_at is None
            or label is None
        ):
            continue
        values[symbol]["event_direction"] = Observation(
            Decimal(item.direction),
            item.observed_at,
            item.received_at,
            f"{item.source}:{item.event_ref}" if item.event_ref else item.source,
        )
        applied[symbol] = label
    return {
        **counts,
        "source": EVENT_DIRECTION_SOURCE,
        "source_state": "wired",
        "first_stored_session": None,
        # A composite of several stores: no single first stored session.
        "first_stored_session_reason": "not_tracked",
        "covered_symbols": len(applied),
        "source_reason": None,
        "symbols": _symbol_states(sorted(values), applied, {}),
    }


async def _add_intraday_move(
    db: AsyncSession,
    market: str,
    cutoff: datetime,
    values: dict[str, dict[str, Observation]],
    bars: Mapping[str, Sequence[Bar]] | None,
) -> dict[str, Any]:
    """Attach the last closed 1-minute move against the previous settled close.

    The reference never comes from the cutoff's own session for KR (hk 7624),
    and a minute bar counts only once it closed and its first receipt is before
    the cutoff. Outside every session of the market nothing is read and every
    symbol is ``stale``: a closed market's last trade is not the current move.
    """
    symbols = sorted(values)
    window = minute_window(market, cutoff)
    if not symbols or bars is None:
        return {
            "source": INTRADAY_MOVE_SOURCE,
            "source_state": "wired",
            "first_stored_session": None,
            "first_stored_session_reason": "no_stored_session",
            "covered_symbols": 0,
            "source_reason": "no_settled_bars" if bars is None else None,
            "symbols": _symbol_states(symbols, {}, {}),
        }
    if window is None:
        return {
            "source": INTRADAY_MOVE_SOURCE,
            "source_state": "wired",
            "first_stored_session": None,
            "first_stored_session_reason": "no_stored_session",
            "covered_symbols": 0,
            "source_reason": "outside_session",
            "symbols": _symbol_states(symbols, {}, dict.fromkeys(symbols, "stale")),
        }
    try:
        async with db.begin_nested():
            observations, reasons, first = await _read_intraday(
                db, market, cutoff, symbols, window, bars
            )
    except ProgrammingError as exc:
        if not _undefined_table(exc):
            raise
        return {
            "source": INTRADAY_MOVE_SOURCE,
            "source_state": "not_collected",
            "first_stored_session": None,
            "first_stored_session_reason": "source_not_collected",
            "covered_symbols": 0,
            "source_reason": "source_table_absent",
            "symbols": _symbol_states(symbols, {}, {}),
        }
    applied: dict[str, str | None] = {}
    for symbol, observation in observations.items():
        if symbol not in values:
            continue
        values[symbol]["intraday_move"] = observation
        applied[symbol] = observation.source
    return {
        "source": INTRADAY_MOVE_SOURCE,
        "source_state": "wired",
        "first_stored_session": first,
        "first_stored_session_reason": None if first else "no_stored_session",
        "covered_symbols": len(applied),
        "source_reason": None if observations else "no_stored_session",
        "symbols": _symbol_states(symbols, applied, reasons),
    }


async def _add_investor_flow(
    db: AsyncSession, cutoff: datetime, values: dict[str, dict[str, Observation]]
) -> dict[str, Any]:
    symbols = sorted(values)
    try:
        async with db.begin_nested():
            (
                observations,
                reasons,
                provisional,
                loaded,
                first,
            ) = await read_investor_flow(db, cutoff, symbols)
    except ProgrammingError as exc:
        if not _undefined_table(exc):
            raise
        return {
            "source": INVESTOR_FLOW_SOURCE,
            "source_state": "not_collected",
            "first_stored_session": None,
            "first_stored_session_reason": "source_not_collected",
            "source_reason": "source_table_absent",
            "covered_symbols": 0,
            "symbols": _symbol_states(symbols, {}, {}),
        }
    for symbol, observation in observations.items():
        values[symbol]["intraday_investor_flow"] = observation
    states = _symbol_states(
        symbols, {symbol: obs.source for symbol, obs in observations.items()}, reasons
    )
    for symbol, flag in provisional.items():
        states[symbol]["provisional"] = flag
    return {
        "source": INVESTOR_FLOW_SOURCE,
        "source_state": "wired",
        "first_stored_session": first,
        "first_stored_session_reason": None if first else "no_stored_session",
        "source_reason": None,
        "covered_symbols": len(observations),
        "loaded": loaded,
        "usable_before_cutoff": len(observations),
        "symbols": states,
    }


_CHART_PATTERNS = text("""
    WITH latest_events AS (
        SELECT DISTINCT ON (e.symbol)
               e.symbol, e.kind, e.direction, e.timeframe, e.state, e.anchors,
               e.first_captured_at,
               r.computed_at
          FROM public.chart_pattern_events e
          JOIN public.chart_pattern_runs r ON r.id = e.run_id
         WHERE e.market = :market AND e.first_captured_at < :cutoff
           AND r.computed_at >= :floor AND r.computed_at < :cutoff
         ORDER BY e.symbol, e.first_captured_at DESC, r.computed_at DESC, e.id DESC
    ), latest_stats AS (
        SELECT DISTINCT ON (s.kind, s.direction, s.timeframe)
               s.kind, s.direction, s.timeframe, s.sample_count,
               s.expectancy_r_wide, r.computed_at
          FROM public.chart_pattern_stats s
          JOIN public.chart_pattern_runs r ON r.id = s.run_id
         WHERE s.market = :market AND r.computed_at < :cutoff
         ORDER BY s.kind, s.direction, s.timeframe, r.computed_at DESC, s.id DESC
    ), first_run AS (
        SELECT min(computed_at) AS first_at
          FROM public.chart_pattern_runs
         WHERE market = :market AND computed_at < :cutoff
    )
    SELECT first_run.first_at, matched.*
      FROM first_run
      LEFT JOIN (
          SELECT e.symbol, e.kind, e.direction, e.state, e.anchors,
                 e.first_captured_at,
                 e.computed_at AS event_computed_at,
                 s.computed_at AS stats_computed_at, s.expectancy_r_wide
            FROM latest_events e
            JOIN latest_stats s USING (kind, direction, timeframe)
           WHERE s.sample_count >= 100 AND s.expectancy_r_wide > 0
      ) matched ON true
""")


def _chart_session_zone(market: str) -> tzinfo:
    return KST if market == "kr" else ET if market == "us" else UTC


def _chart_pattern_floor(market: str, cutoff: datetime) -> datetime | None:
    if market not in ("kr", "us"):
        return cutoff.astimezone(UTC) - timedelta(days=3)
    zone = _chart_session_zone(market)
    day = cutoff.astimezone(zone).date()
    if not is_trading_session(market, day):
        day = previous_trading_session(market, day)
    for _ in range(3):
        if day is None:
            return None
        day = previous_trading_session(market, day)
    return datetime.combine(day, datetime.min.time(), zone) if day else None


async def read_chart_patterns(
    db: AsyncSession, market: str, cutoff: datetime
) -> tuple[dict[str, Observation], dict[str, Any]]:
    """One point-in-time read shared by discovery and provisional scoring."""
    floor = _chart_pattern_floor(market, cutoff)
    observations: dict[str, Observation] = {}
    evidence: dict[str, Any] = {
        "source": CHART_PATTERN_SOURCE,
        "source_state": "wired",
        "first_stored_session": None,
        "source_reason": None,
    }
    if floor is None:
        evidence.update(
            source_state="unavailable", source_reason="session_calendar_unavailable"
        )
        return observations, evidence
    try:
        async with db.begin_nested():
            result = await db.execute(
                _CHART_PATTERNS, {"market": market, "cutoff": cutoff, "floor": floor}
            )
    except ProgrammingError as exc:
        if not _undefined_table(exc):
            raise
        evidence.update(
            source_state="not_collected", source_reason="source_table_absent"
        )
        return observations, evidence

    for row in result.mappings():
        if row["first_at"] is not None:
            evidence["first_stored_session"] = (
                row["first_at"].astimezone(_chart_session_zone(market)).date()
            )
        if row["symbol"] is None:
            continue
        if row["kind"] in ("rectangle", "symmetric_triangle") and row["state"] in (
            "forming",
            "squeeze",
        ):
            # Barlab stores a fallback direction for unbiased consolidations.
            anchors = row["anchors"]
            direction = "bullish" if row["direction"] == "up" else "bearish"
            if (anchors.get("direction") or anchors.get("bias")) != direction:
                continue
        value = row["expectancy_r_wide"]
        if not value.is_finite():
            continue
        captured = row["first_captured_at"]
        observations[row["symbol"]] = Observation(
            value if row["direction"] == "up" else -value,
            captured,
            max(captured, row["event_computed_at"], row["stats_computed_at"]),
            f"chart_pattern:{row['kind']}",
        )
    return observations, evidence


def attach_chart_patterns(
    values: dict[str, dict[str, Observation]],
    observations: Mapping[str, Observation],
    evidence: dict[str, Any],
) -> None:
    used = {}
    for symbol in values.keys() & observations.keys():
        observation = observations[symbol]
        values[symbol]["chart_pattern"] = observation
        used[symbol] = observation.source
    evidence["symbols"] = _symbol_states(sorted(values), used, {})
    evidence["covered_symbols"] = len(used)


async def add_provisional_factors(
    db: AsyncSession,
    market: str,
    cutoff: datetime,
    values: dict[str, dict[str, Observation]],
    bars: Mapping[str, Sequence[Bar]] | None = None,
) -> dict[str, dict[str, Any]]:
    """Attach the provisional factors to every candidate's observations.

    Returns per-factor source evidence for the stored run: which source,
    whether it answered, the first stored session of that source at the
    cutoff, and (under ``symbols``, not stored at run level) the per-symbol
    verdict -- the row's source label when used, else one ``UNUSED_REASONS``
    reason. A symbol without an admissible value simply gets no factor, which
    the ranking reports as missing -- never as zero.

    Evidence is emitted even when the candidate set is empty, so an empty run
    records ``wired`` with only its source's first stored session rather than
    falling back to a "no source" state.
    """
    sources: dict[str, dict[str, Any]] = {}
    if market in FACTOR_MARKETS["rsi_5m"]:
        sources["rsi_5m"] = await _add_rsi_5m(db, cutoff, values)
    if market in FACTOR_MARKETS["sector_strength"]:
        sources["sector_strength"] = await _add_sector_strength(
            db, market, cutoff, values
        )
    if market in FACTOR_MARKETS["event_direction"]:
        sources["event_direction"] = await _add_event_direction(
            db, market, cutoff, values
        )
    if market in FACTOR_MARKETS["intraday_move"]:
        sources["intraday_move"] = await _add_intraday_move(
            db, market, cutoff, values, bars
        )
    if market in FACTOR_MARKETS["intraday_investor_flow"]:
        sources["intraday_investor_flow"] = await _add_investor_flow(db, cutoff, values)
    return sources
