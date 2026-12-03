"""Plan KR swing signal rows and outcome rows from settled bars (hk 8231).

Reads only. The CLI writes the returned plans through ``store``.

Evidence rules (consult 8231-e2d10657):

* A session is claimed only when it is ready: every active universe symbol has
  either a settled bar for the session or a documented no-bar disposition (a
  KRX trading halt or a delisting). A pending or unexplained gap refuses the
  session, so nothing permanent is written.
* A stored bar is settled when its latest write falls on a KST date later than
  its session and its first receipt is either unknown (a legacy row) or also
  falls after the session. Same-day rows (hk 7647 after-hours values) are
  ambiguous and are treated as missing.
* The next-open entry decision is taken once per signal and stored; outcome
  rows are published incrementally, each horizon as soon as it settles, all
  computed from that stored decision.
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
#: First session of the forward window (decision/2026-12-03). Nothing earlier
#: is recorded: the sealed sample must never be written as signal rows.
FORWARD_START = date(2026, 12, 4)

Decision = tuple[str, Decimal | None]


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
class _Loaded:
    session: date
    bar: Bar
    received: datetime | None
    ingested: datetime | None

    @property
    def settled(self) -> bool:
        """The latest write and any known first receipt fall after the session."""
        return (
            self.ingested is not None
            and _kst_date(self.ingested) > self.session
            and (self.received is None or _kst_date(self.received) > self.session)
        )

    @property
    def legacy_settled(self) -> bool:
        """Whether this settled bar relies on an unknown legacy first receipt."""
        return self.received is None and self.settled


@dataclass(frozen=True)
class LabelPlan:
    """What is needed to publish one signal's outcome rows once the entry is known."""

    signal_id: int
    close: Decimal
    signal_item: _Loaded
    forward: tuple[_Loaded, ...]
    stored: Decision | None
    planned: Decision | None
    written: frozenset[tuple[str, int]]


_UNIVERSE_SQL = text(
    """
    SELECT symbol, exchange, krx_trading_suspended, delist_date
    FROM public.kr_symbol_universe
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

_OFFICIAL_EVIDENCE_SQL = text(
    """
    WITH clean_markets AS (
        SELECT array_agg(market) AS markets
        FROM public.krx_official_daily_market_completions
        WHERE session_date = :session_date
          AND row_count > 0
          AND rejected_count = 0
    )
    SELECT official.symbol, official.market, official.close_price,
           official.first_received_at, official.full_day_zero_volume,
           clean_markets.markets AS complete_markets
    FROM clean_markets
    LEFT JOIN public.krx_official_daily AS official
      ON official.session_date = :session_date
    """
)

_SIGNALS_SQL = text(
    """
    SELECT id, session_date, symbol, close, capture_time FROM research.kr_swing_signals
    WHERE session_date < :run_day
    ORDER BY id
    """
)

_ENTRIES_SQL = text(
    "SELECT signal_id, fill_status, entry_price FROM research.kr_swing_entries"
)

_WRITTEN_SQL = text("SELECT signal_id, kind, horizon FROM research.kr_swing_outcomes")


def next_open_is_enterable(capture_time: datetime, entry_session: date) -> bool:
    """True when the close was known before the entry session's regular open.

    A next-open entry is only honest when the signal's evidence arrived before
    that open. A later capture would price the entry from an open that had
    already happened, so such a signal gets no outcome rows (it stays observing).
    """
    opened = datetime.combine(entry_session, rules.REGULAR_OPEN, tzinfo=KST)
    return capture_time <= opened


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

    universe = (await session.execute(_UNIVERSE_SQL)).all()
    symbols = [row.symbol for row in universe]
    series = await _load_bars(
        session,
        symbols,
        day - timedelta(days=LOOKBACK_DAYS),
        day + timedelta(days=1),
    )

    evidence_rows = (
        await session.execute(_OFFICIAL_EVIDENCE_SQL, {"session_date": day})
    ).all()
    complete_markets = set(evidence_rows[0].complete_markets or ())
    official_rows = [row for row in evidence_rows if row.symbol is not None]
    official_by_symbol = {row.symbol: row for row in official_rows}
    official_market_counts = {
        market: sum(row.market == market for row in official_rows)
        for market in ("kospi", "kosdaq")
    }
    official_complete = {"kospi", "kosdaq"} <= complete_markets

    # Readiness comes before any permanent write. Every active symbol must have
    # a settled bar or one documented no-bar disposition. An absent symbol is
    # evidence only when both lists have clean completion markers for the session.
    documented = defaultdict(int)
    unexplained: list[str] = []
    for row in universe:
        has_settled = any(
            item.session == day and item.settled for item in series.get(row.symbol, [])
        )
        if has_settled:
            continue
        halted = row.krx_trading_suspended is True
        delisted = row.delist_date is not None and row.delist_date <= day
        if halted:
            documented["suspended"] += 1
            continue
        if delisted:
            documented["delisted"] += 1
            continue
        official_row = official_by_symbol.get(row.symbol)
        if (
            official_complete
            and official_row is None
            and row.exchange.lower() in official_market_counts
        ):
            documented["official_absent"] += 1
            continue
        if (
            official_complete
            and official_row is not None
            and official_row.market == row.exchange.lower()
            and official_row.full_day_zero_volume is True
            and official_row.first_received_at is not None
            and _kst_date(official_row.first_received_at) > day
        ):
            documented["official_zero_volume"] += 1
            continue
        unexplained.append(row.symbol)
    if unexplained:
        raise SwingRefused("collection_incomplete")

    # A confirmed close is only usable once it was received after the session.
    official = {
        row.symbol: (Decimal(str(row.close_price)), row.first_received_at)
        for row in official_rows
        if row.close_price is not None
        and row.first_received_at is not None
        and _kst_date(row.first_received_at) > day
    }

    required = _trailing_sessions(day, rules.BREAKOUT_LOOKBACK + 1)
    counts = {
        "universe": len(symbols),
        "documented_no_bar": sum(documented.values()),
        "documented_no_bar_suspended": documented["suspended"],
        "documented_no_bar_delisted": documented["delisted"],
        "documented_no_bar_official_absent": documented["official_absent"],
        "documented_no_bar_official_zero_volume": documented["official_zero_volume"],
        "official_kospi_rows": official_market_counts["kospi"],
        "official_kosdaq_rows": official_market_counts["kosdaq"],
        "official_kospi_complete": int("kospi" in complete_markets),
        "official_kosdaq_complete": int("kosdaq" in complete_markets),
        "incomplete_history": 0,
        "unsettled_bar": 0,
        "legacy_settled_bars": 0,
        "insufficient_history": 0,
        "evaluable": 0,
    }
    evaluations: dict[str, tuple[rules.Evaluation, datetime, str]] = {}
    for symbol in symbols:
        upto = [item for item in series.get(symbol, []) if item.session <= day]
        if not upto or upto[-1].session != day:
            continue  # documented no-bar disposition: counted above, not evaluated
        # Only the required window decides the symbol; older rows never do.
        window = [item for item in upto if item.session in required]
        if {item.session for item in window} != required:
            # A missing session inside the window makes the 200-session high
            # and the averages wrong; skip the symbol rather than guess.
            counts["incomplete_history"] += 1
            continue
        counts["legacy_settled_bars"] += sum(item.legacy_settled for item in window)
        if not all(item.settled for item in window):
            counts["unsettled_bar"] += 1
            continue
        window.sort(key=lambda item: item.session)
        bars = [item.bar for item in window]
        if symbol in official:
            close_price, capture_time = official[symbol]
            source = "krx_official_daily"
            bars[-1] = replace(bars[-1], close=close_price)
        else:
            # Legacy rows have no first receipt, so their last write is the
            # only available capture evidence.
            capture_time = max(
                moment
                for moment in (window[-1].received, window[-1].ingested)
                if moment is not None
            )
            source = "kr_candles_1d"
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


def publish_items(
    plan: LabelPlan, decision: Decision
) -> list[tuple[OutcomeRow, datetime]]:
    """Outcome rows not yet written, each with its evidence timestamp.

    ``decision`` is the stored next-open decision. Every row is computed from it,
    so the same signal publishes the same entry however often it runs.
    """
    forward = [item.bar for item in plan.forward]
    items: list[tuple[OutcomeRow, datetime]] = []
    for row in rules.label(plan.close, forward, decision=decision):
        if (row.kind, row.horizon) in plan.written:
            continue
        used_count = row.horizon if row.kind == "horizon" else rules.TOUCH_WINDOW
        used = [plan.signal_item, *plan.forward[:used_count]]
        evidence = max(item.ingested for item in used if item.ingested is not None)
        items.append((row, evidence))
    return items


async def plan_labels(
    session: AsyncSession, *, run_day: date | None = None
) -> list[LabelPlan]:
    """Label plans for recorded signals with at least one new horizon settled.

    Nothing is written here. The CLI stores each signal's entry decision once
    and publishes its eligible horizon rows from that decision.
    """
    current = run_day if run_day is not None else today_kst()
    signals = (await session.execute(_SIGNALS_SQL, {"run_day": current})).all()
    if not signals:
        return []
    stored: dict[int, Decision] = {}
    for row in (await session.execute(_ENTRIES_SQL)).all():
        price = None if row.entry_price is None else Decimal(str(row.entry_price))
        stored[row.signal_id] = (row.fill_status, price)
    written: dict[int, set[tuple[str, int]]] = defaultdict(set)
    for row in (await session.execute(_WRITTEN_SQL)).all():
        written[row.signal_id].add((row.kind, row.horizon))
    symbols = sorted({row.symbol for row in signals})
    earliest = min(row.session_date for row in signals)
    series = await _load_bars(session, symbols, earliest, current)

    plans: list[LabelPlan] = []
    for row in signals:
        history = series.get(row.symbol, [])
        signal_item = next(
            (item for item in history if item.session == row.session_date), None
        )
        if signal_item is None or not signal_item.settled:
            continue
        forward = _forward_items(history, row.session_date, current)
        if forward and not next_open_is_enterable(row.capture_time, forward[0].session):
            continue  # evidence arrived after the entry open: not enterable
        close = Decimal(str(row.close))
        already = stored.get(row.id)
        planned = None
        if already is None and forward:
            planned = rules.decide_entry(close, forward[0].bar)
        decision = already if already is not None else planned
        if decision is None:
            continue  # entry pending: no evidence yet
        plan = LabelPlan(
            signal_id=row.id,
            close=close,
            signal_item=signal_item,
            forward=tuple(forward),
            stored=already,
            planned=planned,
            written=frozenset(written.get(row.id, set())),
        )
        if publish_items(plan, decision):
            plans.append(plan)
    return plans
