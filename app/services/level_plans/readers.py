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
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from functools import lru_cache
from zoneinfo import ZoneInfo

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.binance_demo_lifecycle import OwnedPosition
from app.services.collection_usage import record_collection_reader_hits
from app.services.kr_session_replay.reader import decision_closes
from app.services.level_plans.rules import (
    Bar,
    DailyPlanBound,
    NonPriceInputs,
    WatchlistBound,
)
from app.services.level_plans.vocabulary import (
    CRYPTO_EXPIRY_DAYS,
    CRYPTO_MARKETS,
    EQUITY_EXPIRY_SESSIONS,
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
    market the registry does not name yields an empty mapping, so its covered
    candidates stay ``mock_only`` (hk 8354: a listed ``us`` symbol is only
    live-eligible when its plan strategy is also ``live`` in the registry).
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


#: The plan strategies of ``market`` that sit at stage ``live`` in the registry.
#: hk 7454 may not be applied yet, and a missing view reads as "no live
#: strategy" (mock) through the read's own failure, never as a guess.
_LIVE_STRATEGIES = text(
    """
    SELECT strategy_id
      FROM public.strategy_registry_current
     WHERE stage = 'live' AND CAST(:market AS text) = ANY (markets)
    """
)


async def live_strategy_ids(db: AsyncSession, market: str) -> frozenset[str]:
    """The strategy ids the registry shows ``live`` for ``market`` (hk 8354).

    Empty when the view is absent or the read fails: a plan is then a mock level,
    which is the safe direction. The mapping markets are the registry's own
    (``kr``, ``us``, ...), not the plan markets; a ``kr_nxt`` plan asks for ``kr``.

    🔴 The read runs inside a **SAVEPOINT**: an absent view or a denied SELECT is a
    SQL error and PostgreSQL then aborts the whole transaction, so the caller's next
    statement (``build_all`` reuses one session across markets) would fail. Rolling
    the savepoint back leaves the caller's transaction usable.
    """
    try:
        async with db.begin_nested():
            live = await _rows(db, _LIVE_STRATEGIES, {"market": market})
    except Exception as exc:  # noqa: BLE001 - an unreadable registry plans mock
        logger.warning(
            "level plan live strategies unreadable: error_class=%s", type(exc).__name__
        )
        return frozenset()
    return frozenset(str(row.strategy_id) for row in live)


_DAILY_PLAN_ROWS = text(
    """
    SELECT r.symbol, r.row_kind, r.account_ref, r.action, r.body, v.seq
      FROM review.daily_plan_heads h
      JOIN review.daily_plan_versions v ON v.head_id = h.id
      JOIN review.daily_plan_rows r ON r.version_id = v.id
     WHERE h.market = 'kr' AND h.session_date = :session_date
       AND v.status = 'PUBLISHED' AND r.symbol IN :symbols
     ORDER BY r.symbol, v.seq DESC
    """
).bindparams(bindparam("symbols", expanding=True))
#: Row actions a new buy may be built on top of.
_ACTIONABLE_ACTIONS = frozenset({"new", "add", "watch"})


def _row_key(row: object) -> tuple[str, str, str | None]:
    """The daily-plan row identity across versions (candidate vs holding)."""
    return (row.symbol, row.row_kind, row.account_ref)


async def daily_plan_bounds(
    db: AsyncSession, session_date: date, symbols: Sequence[str]
) -> dict[str, DailyPlanBound]:
    """The effective published KR daily-plan rows per symbol, folded.

    Versions carry only changed rows and a symbol can hold a candidate row and
    a holding row per account, so the effective set is the latest row for each
    ``(symbol, row_kind, account_ref)`` across the published versions. The
    bound is conservative: any effective row that is not a buy/watch action
    makes the symbol non-actionable, the buy cap is the smallest published
    ``max_buy_price``, the sell floor the largest ``min_sell_price`` and the
    expiry the earliest ``valid_until``. The level-plan producer never writes
    daily-plan rows (that writer owns the version chain).
    """
    if not symbols:
        return {}
    rows = await _rows(
        db,
        _DAILY_PLAN_ROWS,
        {"session_date": session_date, "symbols": list(symbols)},
    )
    if rows:
        await record_collection_reader_hits("daily_plan_heads", kind="strategy")
    effective: dict[tuple[str, str, str | None], object] = {}
    for row in rows:  # newest seq first; the first row per key wins
        effective.setdefault(_row_key(row), row)

    grouped: dict[str, list[object]] = {}
    for row in effective.values():
        grouped.setdefault(row.symbol, []).append(row)

    bounds: dict[str, DailyPlanBound] = {}
    for symbol, rows_for_symbol in grouped.items():
        buy_caps: list[Decimal] = []
        sell_floors: list[Decimal] = []
        expiries: list[datetime] = []
        actionable = True
        for row in rows_for_symbol:
            if row.action not in _ACTIONABLE_ACTIONS:
                actionable = False
            body = row.body or {}
            cap = _optional_decimal(body.get("max_buy_price"))
            if cap is not None:
                buy_caps.append(cap)
            floor = _optional_decimal(body.get("min_sell_price"))
            if floor is not None:
                sell_floors.append(floor)
            until = _optional_time(body.get("valid_until"))
            if until is not None:
                expiries.append(until)
        bounds[symbol] = DailyPlanBound(
            version_seq=max(int(row.seq) for row in rows_for_symbol),
            actionable=actionable,
            max_buy_price=min(buy_caps) if buy_caps else None,
            min_sell_price=max(sell_floors) if sell_floors else None,
            valid_until=min(expiries) if expiries else None,
            actions=tuple(sorted({row.action for row in rows_for_symbol})),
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
    nxt = session_calendar.next_trading_session(exchange, today)
    if nxt is None:
        raise CalendarUnavailable("no_session")
    return nxt


async def valid_until_for(
    market: str, session_date: date, cutoff: datetime
) -> datetime:
    """Plan expiry: equity end of the Nth trading session, crypto in days."""
    from app.services.market_events import session_calendar

    if market in CRYPTO_MARKETS:
        return cutoff + timedelta(days=CRYPTO_EXPIRY_DAYS)
    exchange = _exchange(market)
    try:
        sessions = session_calendar.trading_sessions_in_range(
            exchange, session_date, session_date + timedelta(days=21)
        )
    except Exception as exc:  # noqa: BLE001 - an unreadable calendar refuses
        raise CalendarUnavailable("calendar_unreadable") from exc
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
    await record_collection_reader_hits("kr_symbol_trading_flags", kind="strategy")
    return {row.symbol for row in rows}


_SCORING_RUNS_PRESENT = text(
    "SELECT to_regclass('review.candidate_scoring_runs') IS NOT NULL"
)

#: One stored scoring run: the newest match of the given bounds. A ``latest``
#: build asks for the mapped market since a cutoff, a pinned build asks by id.
_SCORING_RUN = text(
    """
    SELECT id, market, cutoff_at, stored_at, payload
      FROM review.candidate_scoring_runs
     WHERE (CAST(:run_id AS uuid) IS NULL OR id = CAST(:run_id AS uuid))
       AND (CAST(:market AS text) IS NULL OR market = CAST(:market AS text))
       AND (
           CAST(:since AS timestamptz) IS NULL
           OR cutoff_at >= CAST(:since AS timestamptz)
       )
     ORDER BY cutoff_at DESC, stored_at DESC, id DESC
     LIMIT 1
    """
)


async def scoring_run(
    db: AsyncSession,
    *,
    market: str | None = None,
    run_id: str | None = None,
    since: datetime | None = None,
) -> dict | None:
    """A stored candidate-scoring run, or ``None`` when no row matches.

    The scoring table is read only when it exists; a missing table is a missing
    run, never an error of the plan build.
    """
    if not (await db.execute(_SCORING_RUNS_PRESENT)).scalar_one():
        return None
    row = (
        (
            await db.execute(
                _SCORING_RUN,
                {"market": market, "run_id": run_id, "since": since},
            )
        )
        .mappings()
        .one_or_none()
    )
    return None if row is None else dict(row)


_NXT_ELIGIBLE = text(
    "SELECT symbol FROM public.kr_symbol_universe "
    "WHERE nxt_eligible AND symbol IN :symbols"
).bindparams(bindparam("symbols", expanding=True))


async def nxt_eligible_symbols(db: AsyncSession, symbols: Sequence[str]) -> set[str]:
    """The subset of ``symbols`` the stored universe marks NXT-eligible."""
    if not symbols:
        return set()
    rows = await _rows(db, _NXT_ELIGIBLE, {"symbols": list(symbols)})
    await record_collection_reader_hits("kr_symbol_universe", kind="strategy")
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
        SELECT symbol, time, open, high, low, close, volume, value
          FROM (
            SELECT symbol, time, open, high, low, close, volume, value,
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
        SELECT symbol, time, open, high, low, close, volume, value
          FROM (
            SELECT symbol, time, open, high, low, close, volume, value,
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
           c.base_volume AS volume, c.quote_volume AS value
      FROM (
        SELECT instrument_id, time, open, high, low, close, base_volume, quote_volume,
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


#: KR daily bars are final after the after-market window closes (20:00 KST).
_KR_FINAL_KST = time(20, 0)
#: Last-resort US close when the calendar cannot classify the session.
_US_FALLBACK_ET = time(20, 0)


@lru_cache(maxsize=1024)
def _us_session_close(day: date) -> datetime | None:
    from app.services.market_events import session_calendar

    bounds = session_calendar.regular_session_bounds("us", day)
    return None if bounds is None else bounds[1]


def _session_close(market: str, bar_time: datetime) -> datetime:
    """When a daily bar became a completed bar, for cutoff comparisons.

    Daily bars carry a session date (or a UTC day for crypto). A bar is closed
    at its market-local session end, not at a UTC midnight: KR bars are final
    after the 20:00 KST after-market window, US bars at the XNYS close (the
    calendar models early closes) and crypto bars at the next UTC midnight.
    Using the UTC midnight of the next local date would hold yesterday's KR bar
    until 09:00 KST and silently plan every market from the bar before it.
    """
    if market in CRYPTO_MARKETS:
        return bar_time + timedelta(days=1)
    if market in ("kr", "kr_nxt"):
        day = bar_time.astimezone(_KST).date()
        return datetime.combine(day, _KR_FINAL_KST, tzinfo=_KST).astimezone(UTC)
    # US daily bars store the session date at UTC midnight (the same convention
    # app/services/daily_candles/repository._us_close uses), so the UTC date is
    # the bar's date; reading it in ET would shift it back a day.
    day = bar_time.astimezone(UTC).date()
    close = _us_session_close(day)
    if close is not None:
        return close
    return datetime.combine(day, _US_FALLBACK_ET, tzinfo=_ET).astimezone(UTC)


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
            {
                "symbols": list(symbols),
                "ceiling": datetime.combine(local_date(market, cutoff), time(0), UTC)
                if statement_market == "kr"
                else cutoff,
                "limit": _BAR_LIMIT,
            },
        )
        grouped = _group(rows, market, cutoff)
        if statement_market == "kr":
            for symbol, selected in (
                await decision_closes(db, symbols, cutoff)
            ).items():
                history = grouped.get(symbol, ())
                grouped[symbol] = (
                    *(
                        bar
                        for bar in history
                        if bar.time.astimezone(UTC).date() != selected.bar.time.date()
                    ),
                    # The official session turnover is the bar's stored value
                    # (hk 9124); a rebuilt provisional bar has none.
                    replace(selected.bar, value=selected.turnover),
                )[-_BAR_LIMIT:]
        return grouped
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
            value=_optional_decimal(getattr(row, "value", None)),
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


# ---------------------------------------------------------------------------
# Held positions (hk 8024)
# ---------------------------------------------------------------------------

#: A sell order counts as a reservation until the ledger shows it terminal. Both
#: ``status`` and ``lifecycle_state`` are tested because the ledgers update the two
#: at different times; counting an order whose fill is not yet reconciled only
#: shrinks the quantity a plan may sell (the safe direction).
_OPEN_ORDER_STATES = "('accepted', 'pending', 'partial')"
_RESERVATION_WINDOW = timedelta(days=14)
#: ``greatest`` skips NULL arguments, so an open order with no stored quantity must
#: stay NULL (unreadable) instead of reading as zero.
_REMAINING = (
    "CASE WHEN quantity IS NULL THEN NULL "
    "ELSE greatest(quantity - coalesce(filled_qty, 0), 0) END"
)

#: ``_REMAINING`` over the aliased ledger ``l``. The Upbit branch leaves out the
#: sells E1 itself placed for an ``upbit_live`` level-plan reduce intent (hk 8500),
#: for the reason the kis_mock branch below gives: a resting target counted as
#: reserved turns the next build into a ``held_fully_reserved`` watch row and
#: strands the stop leg as ``plan_version_stale``.
_REMAINING_L = (
    "CASE WHEN l.quantity IS NULL THEN NULL "
    "ELSE greatest(l.quantity - coalesce(l.filled_qty, 0), 0) END"
)

#: The mock account's open sell orders, less the ones the E1 issuer itself placed for a
#: level plan *reduce* intent (hk 8063): a resting take-profit (``pre_submit``) or a
#: stop order. A plan must not count them as reserved. Counted, the next build would
#: see the whole position on that order, plan ``held_fully_reserved`` (a watch row,
#: so a new version) and strand the protective stop: the old version's stop request is
#: ``plan_version_stale`` and the new row is not active. The issuer replaces its own
#: order (it reads it, cancels it, waits for the ledger, then issues the next leg), so
#: the shares on it are the plan's to plan, while the broker's own sellable quantity
#: (which the caller reads) still bounds what a new order may sell. A gateway order of
#: any other binding, and every order of another origin, still counts.
#: A gateway order carries ``correlation_id = 'intent-gateway:' || <submit key>`` and
#: a level plan intent's submit key is ``lps:<intent id>``. The LEFT JOIN with
#: ``i.id IS NULL`` is the anti-join (an intent id is unique, so no order doubles).
_KIS_MOCK_OPEN_SELLS = f"""
        SELECT l.symbol AS symbol, l.quantity AS remaining
          FROM review.kis_mock_order_ledger l
          LEFT JOIN review.execution_intents i
            ON i.level_plan_side = 'reduce'
           AND l.correlation_id = 'intent-gateway:lps:' || CAST(i.id AS TEXT)
         WHERE l.side = 'sell' AND l.currency = 'KRW' AND l.created_at >= :since
           AND l.lifecycle_state IN {_OPEN_ORDER_STATES}
           AND i.id IS NULL
"""

#: Per plan market: one SELECT of ``symbol, remaining`` over every order ledger an
#: order for that market can sit in (live and mock, any account), open SELL orders
#: only. ``remaining`` is quantity less the filled quantity where the ledger keeps
#: one, else the whole quantity (a mock ledger without fills over-reserves).
_RESERVATION_SQL: dict[str, str] = {
    "kr": f"""
        SELECT symbol, {_REMAINING} AS remaining
          FROM review.kis_live_order_ledger
         WHERE side = 'sell' AND currency = 'KRW' AND created_at >= :since
           AND (status IN {_OPEN_ORDER_STATES} OR lifecycle_state IN {_OPEN_ORDER_STATES})
        UNION ALL
        SELECT symbol, {_REMAINING}
          FROM review.toss_live_order_ledger
         WHERE side = 'sell' AND market = 'kr' AND operation_kind = 'place'
           AND created_at >= :since AND status IN {_OPEN_ORDER_STATES}
        UNION ALL
        {_KIS_MOCK_OPEN_SELLS}
        UNION ALL
        SELECT symbol, {_REMAINING}
          FROM review.kiwoom_mock_order_ledger
         WHERE side = 'sell' AND market = 'kr' AND operation_kind = 'place'
           AND created_at >= :since AND status IN {_OPEN_ORDER_STATES}
    """,
    "us": f"""
        SELECT symbol, {_REMAINING} AS remaining
          FROM review.live_order_ledger
         WHERE side = 'sell' AND market = 'us' AND created_at >= :since
           AND (status IN {_OPEN_ORDER_STATES} OR lifecycle_state IN {_OPEN_ORDER_STATES})
        UNION ALL
        SELECT symbol, {_REMAINING}
          FROM review.toss_live_order_ledger
         WHERE side = 'sell' AND market = 'us' AND operation_kind = 'place'
           AND created_at >= :since AND status IN {_OPEN_ORDER_STATES}
        UNION ALL
        SELECT symbol, quantity
          FROM review.kis_mock_order_ledger
         WHERE side = 'sell' AND currency = 'USD' AND created_at >= :since
           AND lifecycle_state IN {_OPEN_ORDER_STATES}
        UNION ALL
        SELECT symbol, {_REMAINING}
          FROM review.kiwoom_mock_order_ledger
         WHERE side = 'sell' AND market = 'us' AND operation_kind = 'place'
           AND created_at >= :since AND status IN {_OPEN_ORDER_STATES}
    """,
    "upbit": f"""
        SELECT l.market_symbol AS symbol,
               {_REMAINING_L} AS remaining
          FROM review.live_order_ledger l
          LEFT JOIN review.execution_intents i
            ON i.account = 'upbit_live' AND i.level_plan_side = 'reduce'
           AND l.reason = 'intent_gateway:' || CAST(i.id AS TEXT)
         WHERE l.side = 'sell' AND l.market = 'crypto' AND l.created_at >= :since
           AND (l.status IN {_OPEN_ORDER_STATES}
                OR l.lifecycle_state IN {_OPEN_ORDER_STATES})
           AND i.id IS NULL
    """,
}


#: The kis_mock plan set (hk 8051) reserves against the mock account's own open sell
#: orders only: a live order on the same symbol belongs to another account.
_KIS_MOCK_RESERVATION_SQL = _KIS_MOCK_OPEN_SELLS


@dataclass(frozen=True, slots=True)
class SellReservations:
    """Open sell-order quantity per symbol, or why it could not be read.

    ``known`` is false when any ledger read failed: the producer then keeps the
    held quantity and records ``reason`` rather than guessing a smaller one.
    """

    known: bool
    reason: str | None
    by_symbol: dict[str, Decimal] = field(default_factory=dict)


async def binance_demo_positions(db: AsyncSession) -> dict[str, OwnedPosition]:
    """Read the Spot Demo service's E1 inventory without a broker account call."""
    from app.services.brokers.binance.demo.ledger import BinanceDemoLedgerService

    async with db.begin_nested():
        return await BinanceDemoLedgerService(db).open_e1_spot_positions()


async def sell_reservations(
    db: AsyncSession,
    market: str,
    cutoff: datetime,
    *,
    kis_mock_only: bool = False,
    older_open_orders: bool = False,
) -> SellReservations:
    """Open sell orders for ``market`` as the order ledgers show them at ``cutoff``.

    A market with no reservation query (``binance``, ``us_day``) is unknown, not
    empty. A read error is reported, never turned into "no reservations".
    The report can read the complementary age range to flag still-open orders
    excluded by the producer's reservation window.
    """
    plan_market = "kr" if market in ("kr", "kr_nxt") else market
    if kis_mock_only:
        sql = _KIS_MOCK_RESERVATION_SQL if plan_market == "kr" else None
    else:
        sql = _RESERVATION_SQL.get(plan_market)
    if sql is None:
        return SellReservations(False, "sell_reservation_market_unsupported")
    if older_open_orders:
        sql = sql.replace("created_at >= :since", "created_at < :since")
    try:
        async with db.begin_nested():
            rows = await _rows(db, text(sql), {"since": cutoff - _RESERVATION_WINDOW})
    except Exception as exc:  # noqa: BLE001 - reported, never swallowed as "none"
        logger.warning("level_plans sell reservations failed: %s", type(exc).__name__)
        return SellReservations(False, "sell_reservation_read_failed")
    by_symbol: dict[str, Decimal] = {}
    for row in rows:
        if row.symbol is None or row.remaining is None:
            # An open order whose size cannot be read: its symbol is unknown.
            return SellReservations(False, "sell_reservation_unreadable")
        by_symbol[row.symbol] = by_symbol.get(row.symbol, Decimal(0)) + Decimal(
            row.remaining
        )
    return SellReservations(True, None, by_symbol)


async def held_accounts(db: AsyncSession, market: str, cutoff: datetime):
    """Active-account holdings of a scoring run's market at its cutoff (hk 8024).

    A thin wrapper so the producer reads holdings through this module (and tests
    replace one name). The scoring package owns the query and the account rule. The
    read runs in a savepoint: a failed query must not leave the caller's transaction
    aborted for the bars and inputs read after it.
    """
    from app.services.candidate_scoring.inputs import held_quantities

    async with db.begin_nested():
        return await held_quantities(db, market, cutoff)  # type: ignore[arg-type]
