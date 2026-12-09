"""Plan one KR signal run from settled bars (hk 8600). Reads only.

Inputs are the active KOSPI/KOSDAQ ``STOCK`` universe and settled KRX daily bars
(``public.kr_candles_1d``). A stored bar counts as settled when its latest write
falls on a KST date after its session (hk 7647: a same-day bar is an after-hours
print, never a settled close). A bar written on its own session day is still
accepted when the KRX official daily row for that session, received after the
session, carries the same close and volume (hk 8568 reconciliation); otherwise it
stays unsettled and the symbol is undeterminable (``unsettled_bar``). For
each settled bar, valid KRX official OHLC takes precedence when its open
matches the stored open, as in hk 8568 reconciliation. A positive official close
that disagrees on that same basis without coherent OHLC makes the bar unusable.

The run is refused as ``collection_incomplete`` when too few symbols have a
settled bar for the session, so a partial collection never fixes first-capture
times or an RS percentile computed over a partial universe.
"""

from __future__ import annotations

from bisect import bisect_right
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.timezone import KST, today_kst
from app.services.daily_candles.kr_daily_bars import kr_daily_bar_kst_date
from app.services.kr_signals import rules
from app.services.kr_signals.definitions import (
    DEFINITIONS_V1,
    HIGH52,
    MIN_SESSION_COVERAGE,
    RS,
    VOL,
    Definition,
)
from app.services.market_events.session_calendar import (
    is_trading_session,
    previous_trading_session,
    trading_sessions_in_range,
)

MARKET = "kr"
UNIVERSE_BASIS = "kr_symbol_universe:current_row_at_record(STOCK,KOSPI|KOSDAQ,active)"
#: Calendar lookback for the 252-session high and calendar-year RS anchor.
LOOKBACK_DAYS = 420


class SignalsRefused(RuntimeError):
    """A run that must write nothing. ``code`` is a closed reason."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class RunPlan:
    session_date: date
    sessions: tuple[date, ...]
    result: rules.SessionResult
    counts: dict[str, Any]
    backfilled: bool
    definitions: dict[str, Definition]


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
    SELECT symbol, time, open, high, low, close, volume,
           first_received_at, ingested_at
    FROM public.kr_candles_1d
    WHERE venue = 'KRX' AND symbol = ANY(:symbols)
      AND time >= :start AND time < :end
    ORDER BY symbol, time
    """
)

_OFFICIAL_SQL = text(
    """
    SELECT symbol, session_date, open_price, high_price, low_price, close_price,
           volume, first_received_at
    FROM public.krx_official_daily
    WHERE session_date >= :start AND session_date <= :end
      AND close_price IS NOT NULL AND first_received_at IS NOT NULL
    """
)


@dataclass(frozen=True)
class OfficialEvidence:
    opening: Decimal | None
    high: Decimal | None
    low: Decimal | None
    close: Decimal
    volume: Decimal | None
    received_at: datetime

    def compatible_prices(
        self, stored_open: Decimal
    ) -> tuple[Decimal, Decimal, Decimal] | None:
        if (
            self.opening == stored_open
            and self.high is not None
            and self.low is not None
            and 0 < self.low <= min(stored_open, self.close)
            and max(stored_open, self.close) <= self.high
        ):
            return self.high, self.low, self.close
        return None


def _kst_midnight(day: date) -> datetime:
    return datetime.combine(day, time(0), tzinfo=KST)


def _kst_date(moment: datetime) -> date:
    return kr_daily_bar_kst_date(moment)


def _to_decimal(value: object) -> Decimal:
    return Decimal(str(value))


def _optional_decimal(value: object) -> Decimal | None:
    return None if value is None else _to_decimal(value)


def required_sessions(definitions: dict[str, Definition] | None = None) -> int:
    """Session-count lookback needed for the high and volume signals."""
    defs = definitions if definitions is not None else DEFINITIONS_V1
    return max(
        int(defs[HIGH52].params["window_sessions"])
        + int(defs[HIGH52].params["breakout_recent_sessions"]),
        int(defs[VOL].params["baseline_sessions"]) + 1,
        int(defs[VOL].params["near_high_sessions"]) + 1,
        rules.HALT_LOOKBACK,
    )


def session_window(
    day: date, definitions: dict[str, Definition] | None = None
) -> list[date]:
    """The KRX sessions ending at ``day`` (inclusive) that the definitions need."""
    defs = definitions if definitions is not None else DEFINITIONS_V1
    needed = required_sessions(defs)
    sessions = trading_sessions_in_range(
        MARKET, day - timedelta(days=LOOKBACK_DAYS), day
    )
    earliest_rs = min(rules.rs_anchor_dates(day, defs[RS].params["horizon_months"]))
    anchor_index = bisect_right(sessions, earliest_rs) - 1
    if len(sessions) < needed or sessions[-1] != day or anchor_index < 0:
        raise SignalsRefused("calendar_unknown")
    return sessions[min(len(sessions) - needed, anchor_index) :]


def assemble_universe(
    universe_rows: Iterable[Any],
    bar_rows: Iterable[Any],
    official_rows: Iterable[Any],
    day: date,
) -> tuple[list[rules.SymbolInput], dict[str, int]]:
    """Fold loaded rows into per-symbol inputs. Pure: rows are attribute objects.

    Returns the inputs and input statistics for the run counts.
    """
    official: dict[tuple[str, date], OfficialEvidence] = {}
    for row in official_rows:
        session = row.session_date
        received = row.first_received_at
        if received is None or _kst_date(received) <= session:
            continue  # not received after the session: not confirmed evidence
        official[(row.symbol, session)] = OfficialEvidence(
            opening=_optional_decimal(row.open_price),
            high=_optional_decimal(row.high_price),
            low=_optional_decimal(row.low_price),
            close=_to_decimal(row.close_price),
            volume=_optional_decimal(row.volume),
            received_at=received,
        )
    stats = {
        "official_rows": len(official),
        "official_close_replaced": 0,
        "official_ohlc_replaced": 0,
        "official_close_conflicts": 0,
        "settled_via_official": 0,
    }
    series: dict[str, dict[date, rules.Bar]] = defaultdict(dict)
    for row in bar_rows:
        session = _kst_date(row.time)
        opening = _to_decimal(row.open)
        close = _to_decimal(row.close)
        high = _to_decimal(row.high)
        low = _to_decimal(row.low)
        volume = _to_decimal(row.volume)
        ingested = row.ingested_at
        receipt = row.first_received_at or ingested
        settled = ingested is not None and _kst_date(ingested) > session
        source = "kr_candles_1d"
        close_conflict = False
        evidence = official.get((row.symbol, session))
        if evidence is not None:
            received = evidence.received_at
            if not settled and evidence.close == close and evidence.volume == volume:
                settled = True
                stats["settled_via_official"] += 1
                ingested = received if ingested is None else max(ingested, received)
                receipt = received if receipt is None else max(receipt, received)
            if settled:
                prices = evidence.compatible_prices(opening)
                if prices is not None and prices != (high, low, close):
                    stats["official_close_replaced"] += prices[2] != close
                    stats["official_ohlc_replaced"] += 1
                    high, low, close = prices
                    source = "krx_official_daily"
                elif (
                    prices is None
                    and evidence.opening == opening
                    and 0 < evidence.close != close
                ):
                    close_conflict = True
                    stats["official_close_conflicts"] += 1
                if source == "krx_official_daily" or close_conflict:
                    ingested = received if ingested is None else max(ingested, received)
                    receipt = received if receipt is None else max(receipt, received)
        series[row.symbol][session] = rules.Bar(
            session=session,
            open=opening,
            high=high,
            low=low,
            close=close,
            volume=volume,
            ingested_at=ingested,
            settled=settled,
            close_source=source,
            received_at=receipt,
            official_close_conflict=close_conflict,
        )
    inputs: list[rules.SymbolInput] = []
    for row in universe_rows:
        delisted = row.delist_date is not None and row.delist_date <= day
        inputs.append(
            rules.SymbolInput(
                symbol=row.symbol,
                bars=series.get(row.symbol, {}),
                suspended=row.krx_trading_suspended is True,
                delisted=delisted,
            )
        )
    return inputs, stats


def coverage(inputs: Sequence[rules.SymbolInput], day: date) -> Decimal | None:
    """Share of expected symbols with a settled bar on ``day`` (None if none expected)."""
    expected = [i for i in inputs if not i.suspended and not i.delisted]
    if not expected:
        return None
    have = sum(1 for i in expected if day in i.bars and i.bars[day].settled)
    return Decimal(have) / Decimal(len(expected))


def is_backfilled(day: date, run_day: date) -> bool:
    """True unless ``day`` is the latest settled KRX session as of ``run_day``."""
    return previous_trading_session(MARKET, run_day) != day


async def plan_session(
    session: AsyncSession,
    day: date,
    *,
    run_day: date | None = None,
    definitions: dict[str, Definition] | None = None,
) -> RunPlan:
    """Plan one run for a settled KRX session. Reads only."""
    current = run_day if run_day is not None else today_kst()
    defs = definitions if definitions is not None else DEFINITIONS_V1
    if not is_trading_session(MARKET, day):
        raise SignalsRefused("not_a_session")
    if day >= current:
        raise SignalsRefused("session_not_settled")
    sessions = session_window(day, defs)

    universe = (await session.execute(_UNIVERSE_SQL)).all()
    symbols = [row.symbol for row in universe]
    bar_rows = (
        (
            await session.execute(
                _BARS_SQL,
                {
                    "symbols": symbols,
                    "start": _kst_midnight(sessions[0]),
                    "end": _kst_midnight(day + timedelta(days=1)),
                },
            )
        ).all()
        if symbols
        else []
    )
    official_rows = (
        await session.execute(_OFFICIAL_SQL, {"start": sessions[0], "end": day})
    ).all()
    inputs, stats = assemble_universe(universe, bar_rows, official_rows, day)
    share = coverage(inputs, day)
    if share is None or share < MIN_SESSION_COVERAGE:
        raise SignalsRefused("collection_incomplete")
    result = rules.compute_session(inputs, sessions, defs)
    counts = dict(result.counts)
    counts["inputs"] = {**stats, "session_coverage": format(share, ".4f")}
    return RunPlan(
        session_date=day,
        sessions=tuple(sessions),
        result=result,
        counts=counts,
        backfilled=is_backfilled(day, current),
        definitions=dict(defs),
    )
