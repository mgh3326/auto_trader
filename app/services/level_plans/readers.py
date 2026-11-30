"""Database and public-market readers for level plans. SELECT only.

Every read is bounded and records what it may prove: bars are filtered to
sessions the cutoff can confirm as closed, non-price inputs are filtered to
observations received at or before the cutoff, and the watchlist/daily-plan
bound readers report whether their tables exist. Missing evidence is
``None``/``unknown``; it is never a zero.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.level_plans.rules import (
    Bar,
    DailyPlanBound,
    NonPriceInputs,
    WatchlistBound,
)
from app.services.level_plans.vocabulary import (
    CRYPTO_EXPIRY_DAYS,
    CRYPTO_MARKETS,
    DEFAULT_BUDGET,
    EQUITY_EXPIRY_SESSIONS,
    EQUITY_MARKETS,
    WATCHLIST_MARKET,
)

logger = logging.getLogger(__name__)

_KST = ZoneInfo("Asia/Seoul")
_ET = ZoneInfo("America/New_York")
#: Daily bars fetched per symbol. 60 are used; the rest absorb gaps.
_BAR_LIMIT = 120
#: Sessions read from the KR investor-flow snapshot table.
_FLOW_SESSIONS = 5


class CalendarUnavailable(Exception):
    """The calendar cannot confirm the session or the sessions after it."""


@dataclass(frozen=True, slots=True)
class MarketContext:
    market: str
    session_date: date
    cutoff: datetime
    watchlist_state: str  # present | absent


def local_date(market: str, moment: datetime) -> date:
    return moment.astimezone(_KST if market in ("kr", "kr_nxt") else _ET).date()


def _exchange(market: str) -> str:
    return "kr" if market in ("kr", "kr_nxt") else "us"


async def _rows(db: AsyncSession, statement, params: dict) -> list:
    return list((await db.execute(statement, params)).all())


#: Is the operator watchlist view present? hk 7454 may not be applied yet;
#: absence is reported as ``watchlist_state="absent"``, never guessed.
_WATCHLIST_PRESENT = text(
    "SELECT to_regclass('public.operator_watchlist_current') IS NOT NULL"
)


async def watchlist_bounds(
    db: AsyncSession, market: str
) -> dict[str, WatchlistBound] | None:
    """Watchlist rows for the plan market, or ``None`` when the view is absent.

    ``kr_nxt`` shares the ``kr`` rows; other markets read their own rows. A
    market the registry does not name (``us``) yields an empty mapping, so
    every covered US regular candidate is ``mock_only`` until the registry
    names that market (documented in the contract).
    """
    present = (await db.execute(_WATCHLIST_PRESENT)).scalar_one()
    if not present:
        return None
    registry_market = WATCHLIST_MARKET[market]
    rows = await _rows(
        db,
        text(
            """
            SELECT symbol, budget_krw, allowed_side, max_buy_price, min_sell_price
              FROM public.operator_watchlist_current
             WHERE market = :market
             ORDER BY symbol
            """
        ),
        {"market": registry_market},
    )
    return {
        row.symbol: WatchlistBound(
            market=registry_market,
            symbol=row.symbol,
            budget_krw=Decimal(row.budget_krw),
            allowed_side=row.allowed_side,
            max_buy_price=None
            if row.max_buy_price is None
            else Decimal(row.max_buy_price),
            min_sell_price=None
            if row.min_sell_price is None
            else Decimal(row.min_sell_price),
        )
        for row in rows
    }


_DAILY_PLAN_BOUNDS = text(
    """
    SELECT DISTINCT ON (r.symbol) r.symbol, r.action, r.body, v.seq
      FROM review.daily_plan_heads h
      JOIN review.daily_plan_versions v ON v.head_id = h.id
      JOIN review.daily_plan_rows r ON r.version_id = v.id
     WHERE h.market = 'kr' AND h.session_date = :session_date
       AND v.status = 'PUBLISHED' AND r.symbol IN :symbols
     ORDER BY r.symbol, v.seq DESC
    """
).bindparams(bindparam("symbols", expanding=True))


async def daily_plan_bounds(
    db: AsyncSession, session_date: date, symbols: Sequence[str]
) -> dict[str, DailyPlanBound]:
    """Latest published KR daily-plan row per symbol, or an empty mapping.

    Rows are read newest-version-first; the first row for a symbol is the one
    the published plan still carries. The level-plan producer never writes
    daily-plan rows (that writer owns the version chain), it only stays inside
    what was published.
    """
    if not symbols:
        return {}
    rows = await _rows(
        db,
        _DAILY_PLAN_BOUNDS,
        {"session_date": session_date, "symbols": list(symbols)},
    )
    bounds: dict[str, DailyPlanBound] = {}
    for row in rows:
        body = row.body or {}
        bounds[row.symbol] = DailyPlanBound(
            version_seq=int(row.seq),
            action=row.action,
            max_buy_price=_optional_decimal(body.get("max_buy_price")),
            min_sell_price=_optional_decimal(body.get("min_sell_price")),
            valid_until=_optional_time(body.get("valid_until")),
        )
    return bounds


def _optional_decimal(value: object) -> Decimal | None:
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except (ArithmeticError, ValueError):
        return None


def _optional_time(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.utcoffset() is not None else None


async def session_date_for(market: str, cutoff: datetime) -> date:
    """The plan's session date, or ``CalendarUnavailable`` when unknown."""
    from app.services.market_events import session_calendar

    if market in CRYPTO_MARKETS:
        return cutoff.astimezone(UTC).date()
    exchange = _exchange(market)
    today = local_date(market, cutoff)
    status = session_calendar.trading_session_status(exchange, today)
    if status == "open":
        return today
    if status == "unknown":
        raise CalendarUnavailable("calendar_unknown")
    probe = today
    for _ in range(10):
        nxt = session_calendar.next_trading_session(exchange, probe)
        if nxt is None:
            break
        return nxt
    raise CalendarUnavailable("no_session")


async def valid_until_for(
    market: str, session_date: date, cutoff: datetime
) -> datetime:
    """Plan expiry: equity end of the Nth trading session, crypto in days."""
    from app.services.market_events import session_calendar

    if market in CRYPTO_MARKETS:
        return cutoff + timedelta(days=CRYPTO_EXPIRY_DAYS)
    exchange = _exchange(market)
    sessions = session_calendar.trading_sessions_in_range(
        exchange, session_date, session_date + timedelta(days=21)
    )
    if len(sessions) < EQUITY_EXPIRY_SESSIONS:
        raise CalendarUnavailable("insufficient_sessions")
    target = sessions[EQUITY_EXPIRY_SESSIONS - 1]
    zone = _KST if exchange == "kr" else _ET
    return datetime.combine(target, time(23, 59), tzinfo=zone)


_FLAGS_PRESENT = text(
    "SELECT to_regclass('public.kr_symbol_trading_flags') IS NOT NULL"
)
_HALTED = text(
    """
    SELECT symbol FROM public.kr_symbol_trading_flags
     WHERE category = 'trading_halt' AND state = 'halted' AND symbol IN :symbols
    """
).bindparams(bindparam("symbols", expanding=True))


async def halted_symbols(db: AsyncSession, symbols: Sequence[str]) -> set[str]:
    """KR symbols whose stored trading-halt flag says ``halted``.

    The flag table (hk 6503) is read only when it exists; a missing row is
    unknown, so an absent table never claims a symbol is halted.
    """
    if not symbols:
        return set()
    if not (await db.execute(_FLAGS_PRESENT)).scalar_one():
        return set()
    rows = await _rows(db, _HALTED, {"symbols": list(symbols)})
    return {row.symbol for row in rows}


_KR_TOP = text(
    """
    SELECT s.symbol
      FROM public.invest_screener_snapshots s
      JOIN public.kr_symbol_universe u ON u.symbol = s.symbol
     WHERE s.market = 'kr'
       AND s.snapshot_date = (
           SELECT max(snapshot_date) FROM public.invest_screener_snapshots
            WHERE market = 'kr' AND snapshot_date < :session_date
       )
       AND u.is_active AND u.security_type = 'STOCK'
       AND (NOT :nxt_only OR u.nxt_eligible)
     ORDER BY s.daily_turnover DESC NULLS LAST, s.symbol
     LIMIT :limit
    """
)

_US_TOP = text(
    """
    SELECT s.symbol
      FROM public.invest_screener_snapshots s
      JOIN public.us_symbol_universe u ON u.symbol = s.symbol
     WHERE s.market = 'us'
       AND s.snapshot_date = (
           SELECT max(snapshot_date) FROM public.invest_screener_snapshots
            WHERE market = 'us' AND snapshot_date < :session_date
       )
       AND u.is_active
     ORDER BY s.daily_turnover DESC NULLS LAST, s.symbol
     LIMIT :limit
    """
)

_UPBIT_TOP = text(
    """
    SELECT i.venue_symbol AS symbol
      FROM public.crypto_candles_1d c
      JOIN public.crypto_instruments i ON i.id = c.instrument_id
     WHERE i.venue = 'upbit' AND i.product = 'spot'
       AND i.venue_symbol LIKE 'KRW-%'
       AND c.time > :floor AND c.time <= :cutoff
       AND c.quote_volume IS NOT NULL
     GROUP BY i.venue_symbol
     ORDER BY sum(c.quote_volume) DESC, i.venue_symbol
     LIMIT :limit
    """
)

_ACTIVE_UPBIT = text(
    "SELECT market FROM public.upbit_symbol_universe WHERE is_active AND market IN :symbols"
).bindparams(bindparam("symbols", expanding=True))


async def candidates_for(
    db: AsyncSession,
    market: str,
    *,
    limit: int,
    session_date: date,
    cutoff: datetime,
    watchlist: dict[str, WatchlistBound] | None,
    configured: Sequence[str] = (),
) -> list[str]:
    """Up to ``limit`` candidates: watchlist/configured first, then the venue top.

    The watchlist defines the operator's symbols, so they always come first and
    count toward the cap. Mock venues (Binance) use the configured universe.
    """
    selected: list[str] = []
    seen: set[str] = set()

    def add(symbol: str) -> None:
        if symbol and symbol not in seen and len(selected) < limit:
            seen.add(symbol)
            selected.append(symbol)

    for symbol in configured:
        add(symbol.strip().upper())
    if watchlist:
        for symbol in sorted(watchlist):
            add(symbol)

    remaining = limit - len(selected)
    if remaining <= 0:
        return selected

    if market in ("kr", "kr_nxt"):
        for row in await _rows(
            db,
            _KR_TOP,
            {
                "session_date": session_date,
                "nxt_only": market == "kr_nxt",
                "limit": remaining,
            },
        ):
            add(row.symbol)
    elif market in ("us", "us_day"):
        for row in await _rows(
            db, _US_TOP, {"session_date": session_date, "limit": remaining}
        ):
            add(row.symbol)
    elif market == "upbit":
        rows = await _rows(
            db,
            _UPBIT_TOP,
            {
                "floor": cutoff - timedelta(days=3),
                "cutoff": cutoff,
                "limit": remaining * 3,
            },
        )
        active = {
            row.market
            for row in await _rows(
                db,
                _ACTIVE_UPBIT,
                {"symbols": [row.symbol for row in rows] or [""]},
            )
        }
        for row in rows:
            if row.symbol in active:
                add(row.symbol)
    return selected


_BARS_BY_MARKET = {
    "kr": text(
        """
        SELECT symbol, time, open, high, low, close, volume
          FROM (
            SELECT symbol, time, open, high, low, close, volume,
                   row_number() OVER (
                       PARTITION BY symbol ORDER BY time DESC, source
                   ) AS rn
              FROM public.kr_candles_1d
             WHERE venue = 'KRX' AND symbol IN :symbols AND time < :ceiling
          ) recent
         WHERE rn <= :limit
         ORDER BY symbol, time
        """
    ).bindparams(bindparam("symbols", expanding=True)),
    "us": text(
        """
        SELECT symbol, time, open, high, low, close, volume
          FROM (
            SELECT symbol, time, open, high, low, close, volume,
                   row_number() OVER (
                       PARTITION BY symbol ORDER BY time DESC, exchange
                   ) AS rn
              FROM public.us_candles_1d
             WHERE symbol IN :symbols AND time < :ceiling
          ) recent
         WHERE rn <= :limit
         ORDER BY symbol, time
        """
    ).bindparams(bindparam("symbols", expanding=True)),
}

_CRYPTO_BARS = text(
    """
    SELECT i.venue_symbol AS symbol, c.time, c.open, c.high, c.low, c.close,
           c.base_volume AS volume
      FROM (
        SELECT instrument_id, time, open, high, low, close, base_volume,
               row_number() OVER (PARTITION BY instrument_id ORDER BY time DESC) AS rn
          FROM public.crypto_candles_1d
         WHERE instrument_id = ANY(:instrument_ids) AND time < :ceiling
      ) c
      JOIN public.crypto_instruments i ON i.id = c.instrument_id
     WHERE c.rn <= :limit
     ORDER BY i.venue_symbol, c.time
    """
)

_UPBIT_INSTRUMENTS = text(
    """
    SELECT id, venue_symbol FROM public.crypto_instruments
     WHERE venue = 'upbit' AND product = 'spot' AND venue_symbol IN :symbols
    """
).bindparams(bindparam("symbols", expanding=True))


def _session_close(market: str, bar_time: datetime) -> datetime:
    """When a daily bar became a completed bar, for cutoff comparisons.

    Daily bars carry a session date (or UTC day for crypto); the next midnight
    is the first instant at which the bar is provably closed.
    """
    if market in CRYPTO_MARKETS:
        return bar_time + timedelta(days=1)
    zone = _KST if market in ("kr", "kr_nxt") else _ET
    day = bar_time.astimezone(zone).date()
    return datetime.combine(day + timedelta(days=1), time(0, 0), tzinfo=UTC)


async def bars_for(
    db: AsyncSession,
    market: str,
    symbols: Sequence[str],
    *,
    cutoff: datetime,
) -> dict[str, tuple[Bar, ...]]:
    """Completed daily bars per symbol, oldest first, proven closed at cutoff."""
    if not symbols:
        return {}
    statement_market = {
        "kr_nxt": "kr",
        "us_day": "us",
    }.get(market, market)
    if statement_market in _BARS_BY_MARKET:
        rows = await _rows(
            db,
            _BARS_BY_MARKET[statement_market],
            {"symbols": list(symbols), "ceiling": cutoff, "limit": _BAR_LIMIT},
        )
        return _group(rows, market, cutoff)
    instrument_rows = await _rows(db, _UPBIT_INSTRUMENTS, {"symbols": list(symbols)})
    if not instrument_rows:
        return dict.fromkeys(symbols, ())
    rows = await _rows(
        db,
        _CRYPTO_BARS,
        {
            "instrument_ids": [row.id for row in instrument_rows],
            "ceiling": cutoff,
            "limit": _BAR_LIMIT,
        },
    )
    return _group(rows, market, cutoff)


def _group(rows: Iterable, market: str, cutoff: datetime) -> dict[str, tuple[Bar, ...]]:
    grouped: dict[str, list[Bar]] = {}
    for row in rows:
        if row.time is None or row.time.utcoffset() is None:
            continue
        bar = Bar(
            time=row.time,
            open=Decimal(row.open),
            high=Decimal(row.high),
            low=Decimal(row.low),
            close=Decimal(row.close),
            volume=None if row.volume is None else Decimal(row.volume),
        )
        if _session_close(market, bar.time) > cutoff:
            continue
        grouped.setdefault(row.symbol, []).append(bar)
    return {
        symbol: tuple(sorted(bars, key=lambda item: item.time))
        for symbol, bars in grouped.items()
    }


_FLOW = text(
    """
    SELECT symbol, snapshot_date, foreign_net
      FROM (
        SELECT symbol, snapshot_date, foreign_net,
               row_number() OVER (
                   PARTITION BY symbol ORDER BY snapshot_date DESC
               ) AS rn
          FROM public.investor_flow_snapshots
         WHERE market = 'kr' AND symbol IN :symbols
           AND snapshot_date < :session_date
      ) recent
     WHERE rn <= :sessions
     ORDER BY symbol, snapshot_date DESC
    """
).bindparams(bindparam("symbols", expanding=True))

_DISCLOSURES = text(
    """
    SELECT symbol, count(*) AS n
      FROM public.market_events
     WHERE source IN ('dart', 'naver_disclosure') AND symbol IN :symbols
       AND first_received_at IS NOT NULL AND first_received_at <= :cutoff
       AND event_date >= :since
     GROUP BY symbol
    """
).bindparams(bindparam("symbols", expanding=True))


async def non_price_inputs(
    db: AsyncSession,
    market: str,
    symbols: Sequence[str],
    *,
    cutoff: datetime,
    session_date: date,
    closes: dict[str, Decimal] | None = None,
) -> dict[str, NonPriceInputs]:
    """Point-in-time non-price evidence; only KR sources exist today.

    A symbol without flow rows or without recent disclosures carries ``None``
    for that input — unknown, not zero — and the plan records no rationale for
    it. News direction is never inferred here.
    """
    if not symbols or market not in ("kr", "kr_nxt"):
        return {}
    flow_rows = await _rows(
        db,
        _FLOW,
        {
            "symbols": list(symbols),
            "session_date": session_date,
            "sessions": _FLOW_SESSIONS,
        },
    )
    totals: dict[str, Decimal] = {}
    for row in flow_rows:
        if row.foreign_net is None:
            continue
        totals[row.symbol] = totals.get(row.symbol, Decimal(0)) + Decimal(
            row.foreign_net
        )
    disclosure_rows = await _rows(
        db,
        _DISCLOSURES,
        {
            "symbols": list(symbols),
            "cutoff": cutoff,
            "since": session_date - timedelta(days=10),
        },
    )
    counts = {row.symbol: int(row.n) for row in disclosure_rows}
    closes = closes or {}
    result: dict[str, NonPriceInputs] = {}
    for symbol in symbols:
        result[symbol] = NonPriceInputs(
            foreign_net_5s=totals.get(symbol),
            disclosures_recent=counts.get(symbol),
            consensus_upside_pct=await _consensus_upside(
                db, symbol, cutoff, closes.get(symbol)
            ),
        )
    return result


async def _consensus_upside(
    db: AsyncSession, symbol: str, cutoff: datetime, close: Decimal | None
) -> Decimal | None:
    """Consensus target upside (%) at the cutoff, or ``None`` when unknown.

    The consensus read model returns the latest stored snapshot; a snapshot
    fetched after the cutoff cannot be used, so its ``fetched_at`` is checked
    here. Direction is only the target-versus-close ratio — no news or event
    direction is inferred.
    """
    if close is None or close <= 0:
        return None
    from app.services.fnguide_consensus.query import read_latest_consensus

    try:
        view = await read_latest_consensus(db, symbol)
    except Exception as exc:  # noqa: BLE001 - a missing input is not an error
        logger.warning(
            "level_plans consensus failed for %s: %s", symbol, type(exc).__name__
        )
        return None
    if not isinstance(view, dict) or view.get("status") != "parsed":
        return None
    fetched_at = _optional_time(view.get("fetched_at"))
    if fetched_at is None or fetched_at > cutoff:
        return None
    revision = (view.get("revision") or {}).get("목표주가") or {}
    target = _optional_decimal((revision.get("current") or {}).get("value"))
    if target is None or target <= 0:
        return None
    return (target / close - Decimal(1)) * Decimal(100)


async def exchange_rate(now: datetime) -> tuple[Decimal, str, datetime] | None:
    """Live USD/KRW with its source and observation time, or ``None``."""
    try:
        from app.services.exchange_rate_service import get_usd_krw_rate_details

        quote = await get_usd_krw_rate_details()
    except Exception as exc:  # noqa: BLE001 - a missing rate is a watch reason
        logger.warning("level_plans fx unavailable: %s", type(exc).__name__)
        return None
    rate = _optional_decimal(quote.default_rate)
    if rate is None or not rate.is_finite() or rate <= 0:
        return None
    return rate, str(quote.source), now


def default_budget(market: str) -> Decimal:
    return DEFAULT_BUDGET[market]


def is_equity(market: str) -> bool:
    return market in EQUITY_MARKETS
