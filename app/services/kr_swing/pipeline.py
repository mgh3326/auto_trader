"""Plan KR swing signal rows and outcome rows from settled bars (hk 8231).

Reads only. The CLI writes the returned plans through ``store``. A bar is used
only when its stored version is provably settled: its ``ingested_at`` (the last
write of that row) falls on a KST date later than the bar's own session. Rows
written on the session day itself, including after-hours values stored as the
regular close (hk 7647), are therefore treated as missing. Missing data is
counted, never filled.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.timezone import KST, today_kst
from app.services.daily_candles.kr_daily_bars import kr_daily_bar_kst_date
from app.services.kr_swing import rules
from app.services.kr_swing.rules import Bar, OutcomeRow
from app.services.kr_swing.store import SignalRecord
from app.services.market_events.session_calendar import (
    is_trading_session,
    next_trading_session,
    previous_trading_session,
)

MARKET = "kr"
UNIVERSE_BASIS = "kr_symbol_universe:current_row_at_record"
#: Calendar days of history loaded before the signal session. 200 sessions plus
#: the 120-session SMA fit comfortably inside 500 calendar days.
LOOKBACK_DAYS = 500
#: Collection is complete for a session when settled bars cover at least this
#: share of the universe (rounded up). Delisted or halted names are the slack.
COVERAGE_MIN_PERCENT = 95
#: First session of the forward window (decision/2026-12-03). Nothing earlier
#: is recorded: the sealed sample must never be written as signal rows.
FORWARD_START = date(2026, 12, 4)


class SwingRefused(RuntimeError):
    """A run that must write nothing. ``code`` is a closed reason."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class SessionPlan:
    session_date: date
    records: tuple[SignalRecord, ...]
    counts: dict[str, int]


@dataclass(frozen=True)
class LabelPlan:
    signal_id: int
    rows: tuple[OutcomeRow, ...]
    evidence_at: datetime


_UNIVERSE_SQL = text(
    """
    SELECT symbol FROM public.kr_symbol_universe
    WHERE is_active AND security_type = 'STOCK'
      AND exchange IN ('KOSPI', 'KOSDAQ')
    ORDER BY symbol
    """
)

_BARS_SQL = text(
    """
    SELECT symbol, time, open, high, low, close, value,
           first_received_at, ingested_at
    FROM public.kr_candles_1d
    WHERE venue = 'KRX' AND symbol = ANY(:symbols)
      AND time >= :start AND time < :end
    ORDER BY symbol, time
    """
)

_OFFICIAL_SQL = text(
    """
    SELECT symbol, close_price, first_received_at
    FROM public.krx_official_daily
    WHERE session_date = :session_date AND symbol = ANY(:symbols)
      AND close_price IS NOT NULL
    """
)

_SIGNALS_SQL = text(
    """
    SELECT id, session_date, symbol, close FROM research.kr_swing_signals
    WHERE session_date < :run_day
    ORDER BY id
    """
)

_LABELLED_SQL = text("SELECT DISTINCT signal_id FROM research.kr_swing_outcomes")


def _kst_midnight(day: date) -> datetime:
    return datetime.combine(day, time(0), tzinfo=KST)


def _kst_date(moment: datetime) -> date:
    return kr_daily_bar_kst_date(moment)


def _trailing_sessions(day: date, count: int) -> frozenset[date]:
    """The ``count`` KRX sessions ending at ``day`` (inclusive), from the calendar."""
    sessions = [day]
    cursor = day
    while len(sessions) < count:
        prior = previous_trading_session(MARKET, cursor)
        if prior is None:
            raise SwingRefused("calendar_unknown")
        sessions.append(prior)
        cursor = prior
    return frozenset(sessions)


@dataclass(frozen=True)
class _Loaded:
    session: date
    bar: Bar
    received: datetime | None
    ingested: datetime | None

    @property
    def settled(self) -> bool:
        """Stored version provably written after its own session day."""
        return self.ingested is not None and _kst_date(self.ingested) > self.session


async def _load_bars(
    session: AsyncSession,
    symbols: Sequence[str],
    start_day: date,
    end_day: date,
) -> dict[str, list[_Loaded]]:
    """KRX daily bars whose KST session date lies in [start_day, end_day)."""
    if not symbols:
        return {}
    result = await session.execute(
        _BARS_SQL,
        {
            "symbols": list(symbols),
            "start": _kst_midnight(start_day),
            "end": _kst_midnight(end_day),
        },
    )
    series: dict[str, list[_Loaded]] = defaultdict(list)
    for row in result.all():
        session_day = _kst_date(row.time)
        bar = Bar(
            session=session_day,
            open=Decimal(str(row.open)),
            high=Decimal(str(row.high)),
            low=Decimal(str(row.low)),
            close=Decimal(str(row.close)),
            value=Decimal(str(row.value)),
        )
        series[row.symbol].append(
            _Loaded(session_day, bar, row.first_received_at, row.ingested_at)
        )
    return dict(series)


async def plan_session(
    session: AsyncSession, day: date, *, run_day: date | None = None
) -> SessionPlan:
    """Plan the signal rows for one settled KRX session. Reads only."""
    current = run_day if run_day is not None else today_kst()
    if not is_trading_session(MARKET, day):
        raise SwingRefused("not_a_session")
    if day >= current:
        raise SwingRefused("session_not_settled")
    nxt = next_trading_session(MARKET, day)
    if nxt is None:
        raise SwingRefused("calendar_unknown")
    opened = datetime.combine(nxt, rules.REGULAR_OPEN, tzinfo=KST)

    symbols = [row.symbol for row in (await session.execute(_UNIVERSE_SQL)).all()]
    series = await _load_bars(
        session,
        symbols,
        day - timedelta(days=LOOKBACK_DAYS),
        day + timedelta(days=1),
    )
    official_rows = (
        await session.execute(
            _OFFICIAL_SQL, {"session_date": day, "symbols": list(symbols)}
        )
    ).all()
    # A confirmed close is only usable once it was received after the session.
    official = {
        row.symbol: (Decimal(str(row.close_price)), row.first_received_at)
        for row in official_rows
        if row.first_received_at is not None and _kst_date(row.first_received_at) > day
    }

    # The trailing window the rule reads: the 200-session high, the SMAs and
    # the relative-strength base all sit inside these sessions.
    required = _trailing_sessions(day, rules.BREAKOUT_LOOKBACK + 1)
    settled_today = sum(
        1
        for symbol in symbols
        if any(item.session == day and item.settled for item in series.get(symbol, []))
    )
    needed = (len(symbols) * COVERAGE_MIN_PERCENT + 99) // 100
    if settled_today < needed:
        raise SwingRefused("collection_incomplete")

    counts = {
        "universe": len(symbols),
        "settled_today": settled_today,
        "incomplete_history": 0,
        "bar_missing": 0,
        "unsettled_bar": 0,
        "confirmation_missing": 0,
        "insufficient_history": 0,
        "evaluable": 0,
    }
    evaluations: dict[str, tuple[rules.Evaluation, datetime, str]] = {}
    for symbol in symbols:
        rows = series.get(symbol, [])
        upto = [item for item in rows if item.session <= day]
        if not upto or upto[-1].session != day:
            counts["bar_missing"] += 1
            continue
        if not required <= {item.session for item in upto}:
            # A missing session inside the window makes the 200-session high
            # and the averages wrong; skip the symbol rather than guess.
            counts["incomplete_history"] += 1
            continue
        if not all(item.settled for item in upto):
            # Any provisional bar in the window makes the history unreliable.
            counts["unsettled_bar"] += 1
            continue
        bars = [item.bar for item in upto]
        if symbol in official:
            close_price, capture_time = official[symbol]
            source = "krx_official_daily"
            bars[-1] = replace(bars[-1], close=close_price)
        else:
            # The stored close is the version written at ``ingested``; a later
            # revision keeps the first received time, so take the later of the two.
            received = upto[-1].received
            ingested = upto[-1].ingested
            capture_time = max(received, ingested) if received and ingested else None
            source = "kr_candles_1d"
        if capture_time is None:
            counts["confirmation_missing"] += 1
            continue
        evaluation = rules.evaluate(bars)
        if evaluation is None:
            counts["insufficient_history"] += 1
            continue
        counts["evaluable"] += 1
        evaluations[symbol] = (evaluation, capture_time, source)

    group_a = sorted(sym for sym, (ev, _, _) in evaluations.items() if ev.group_a)
    group_b = sorted(sym for sym, (ev, _, _) in evaluations.items() if ev.group_b)
    # Performance groups exclude the display-only checks; the control count
    # matches the performance group A, so display-only names never change it.
    performance_a = [s for s in group_a if s not in rules.DISPLAY_ONLY_SYMBOLS]
    pool = {
        sym: (ev.relative_strength, ev.median_value)
        for sym, (ev, _, _) in evaluations.items()
        if sym not in rules.DISPLAY_ONLY_SYMBOLS
    }
    group_c = rules.select_control(
        pool, count=len(performance_a), exclude=frozenset(performance_a)
    )
    counts.update(
        {"group_a": len(group_a), "group_b": len(group_b), "group_c": len(group_c)}
    )

    records: list[SignalRecord] = []
    for grp, members in (
        (rules.GROUP_A, group_a),
        (rules.GROUP_B, group_b),
        (rules.GROUP_C, group_c),
    ):
        for symbol in members:
            evaluation, capture_time, source = evaluations[symbol]
            conditions: dict[str, object] = dict(evaluation.conditions())
            conditions["capture_after_open"] = capture_time > opened
            if grp == rules.GROUP_C:
                conditions["control"] = {
                    "matched_to": rules.GROUP_A,
                    "count": len(performance_a),
                    "pool": len(pool),
                }
            records.append(
                SignalRecord(
                    rule_version=rules.RULE_VERSION,
                    session_date=day,
                    symbol=symbol,
                    grp=grp,
                    display_only=symbol in rules.DISPLAY_ONLY_SYMBOLS,
                    close=evaluation.close,
                    conditions=conditions,
                    capture_time=capture_time,
                    capture_source=source,
                    first_enterable_at=opened,
                    universe_basis=UNIVERSE_BASIS,
                )
            )
    return SessionPlan(session_date=day, records=tuple(records), counts=counts)


def _forward_items(
    series: Sequence[_Loaded], signal_day: date, run_day: date
) -> list[_Loaded]:
    """Settled, contiguous sessions after the signal, up to the touch window."""
    by_session = {item.session: item for item in series}
    forward: list[_Loaded] = []
    cursor = signal_day
    for _ in range(rules.TOUCH_WINDOW):
        nxt = next_trading_session(MARKET, cursor)
        if nxt is None or nxt >= run_day:
            break
        item = by_session.get(nxt)
        if item is None or not item.settled:
            break
        forward.append(item)
        cursor = nxt
    return forward


async def plan_labels(
    session: AsyncSession, *, run_day: date | None = None
) -> list[LabelPlan]:
    """Outcome sets for recorded signals whose horizon 20 is fully settled.

    A signal's rows are written as one set, once, after its last horizon
    settles. Until then nothing is stored, so no horizon is ever computed from
    a later, revised version of the same bars.
    """
    current = run_day if run_day is not None else today_kst()
    signals = (await session.execute(_SIGNALS_SQL, {"run_day": current})).all()
    if not signals:
        return []
    labelled = {row[0] for row in (await session.execute(_LABELLED_SQL)).all()}
    symbols = sorted({row.symbol for row in signals})
    earliest = min(row.session_date for row in signals)
    series = await _load_bars(session, symbols, earliest, current)
    plans: list[LabelPlan] = []
    for row in signals:
        if row.id in labelled:
            continue
        history = series.get(row.symbol, [])
        signal_item = next(
            (item for item in history if item.session == row.session_date), None
        )
        if signal_item is None or not signal_item.settled:
            continue
        forward = _forward_items(history, row.session_date, current)
        if len(forward) < rules.TOUCH_WINDOW:
            continue
        rows = rules.label(Decimal(str(row.close)), [item.bar for item in forward])
        evidence = max(
            item.ingested for item in [signal_item, *forward] if item.ingested
        )
        plans.append(
            LabelPlan(signal_id=row.id, rows=tuple(rows), evidence_at=evidence)
        )
    return plans
