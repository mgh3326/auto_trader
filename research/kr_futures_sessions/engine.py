"""Pure scoring engine for one fixed mini KOSPI200 rule."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import date, datetime, timedelta
from decimal import ROUND_FLOOR, Decimal
from typing import Literal

Session = Literal["FUT_DAY", "FUT_NIGHT", "UNKNOWN"]


@dataclass(frozen=True, slots=True)
class Bar:
    time_utc: datetime
    symbol: str
    session_date: date | None
    session_segment: Session
    roll_state: str
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal


@dataclass(frozen=True, slots=True)
class SessionScope:
    session_date: date
    symbol: str
    session_segment: Literal["FUT_DAY", "FUT_NIGHT"]


@dataclass(frozen=True, slots=True)
class SessionScore:
    session_date: str
    symbol: str
    session_segment: str
    status: str
    bars: int
    complete: bool
    eligible_signals: int
    entries: int
    exits: int
    zero_sized_entries: int
    gross_points: str | None
    net_points: str | None
    roll_states: tuple[str, ...]
    carry_study: str

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


def size_contracts(
    *,
    entry_price: Decimal,
    stop_points: Decimal,
    point_value_krw: Decimal,
    risk_budget_krw: Decimal,
    max_contracts: int = 1,
) -> int:
    """Size from a fixed stop; never round a too-large contract up to one."""
    if min(entry_price, stop_points, point_value_krw, risk_budget_krw) <= 0:
        raise ValueError("price, stop, point value, and risk budget must be positive")
    if max_contracts < 0:
        raise ValueError("max_contracts must be non-negative")
    risk_per_contract = stop_points * point_value_krw
    return min(
        max_contracts,
        int(
            (risk_budget_krw / risk_per_contract).to_integral_value(
                rounding=ROUND_FLOOR
            )
        ),
    )


def _validate_bars(bars: list[Bar]) -> list[Bar]:
    ordered = sorted(bars, key=lambda bar: bar.time_utc)
    seen: set[tuple[datetime, date | None, str, str]] = set()
    for bar in ordered:
        if bar.time_utc.tzinfo is None or bar.time_utc.utcoffset() != timedelta(0):
            raise ValueError("time_utc must be timezone-aware UTC")
        identity = (bar.time_utc, bar.session_date, bar.symbol, bar.session_segment)
        if identity in seen:
            raise ValueError("duplicate time_utc within a session")
        seen.add(identity)
        if bar.session_segment not in ("FUT_DAY", "FUT_NIGHT", "UNKNOWN"):
            raise ValueError("unsupported session_segment")
        if bar.session_date is None:
            raise ValueError("scored bars require a known session_date")
        if min(bar.open, bar.high, bar.low, bar.close) <= 0:
            raise ValueError("OHLC values must be positive")
        if bar.low > min(bar.open, bar.close) or bar.high < max(bar.open, bar.close):
            raise ValueError("invalid OHLC bounds")
    return ordered


def score_sessions(
    bars: list[Bar],
    scopes: list[SessionScope],
    *,
    cost_per_side_points: Decimal | None,
    risk_budget_krw: Decimal = Decimal("1000000"),
    stop_points: Decimal = Decimal("20.0"),
    point_value_krw: Decimal = Decimal("50000"),
) -> list[SessionScore]:
    """Score SMA(5)>SMA(20) independently per requested session scope.

    A next-bar open is required for signal entries and crossover exits. Any
    remaining position is flattened at the final bar close. Missing scopes are
    explicit UNKNOWN rows; UNKNOWN input bars are never treated as tradable.
    """
    if cost_per_side_points is not None and cost_per_side_points < 0:
        raise ValueError("cost_per_side_points must be non-negative")
    grouped: dict[tuple[date, str, str], list[Bar]] = defaultdict(list)
    for bar in _validate_bars(bars):
        if bar.session_segment != "UNKNOWN":
            grouped[(bar.session_date, bar.symbol, bar.session_segment)].append(bar)

    results: list[SessionScore] = []
    for scope in scopes:
        key = (scope.session_date, scope.symbol, scope.session_segment)
        rows = grouped.get(key, [])
        if not rows:
            results.append(
                SessionScore(
                    scope.session_date.isoformat(),
                    scope.symbol,
                    scope.session_segment,
                    "UNKNOWN",
                    0,
                    False,
                    0,
                    0,
                    0,
                    0,
                    None,
                    None,
                    (),
                    "not studied",
                )
            )
            continue

        rows = sorted(rows, key=lambda row: row.time_utc)
        closes = [row.close for row in rows]
        position = 0
        entry_price: Decimal | None = None
        gross = Decimal("0")
        eligible = entries = exits = zero_sized = 0
        for index, _row in enumerate(rows):
            if index < 19:
                continue
            fast = sum(closes[index - 4 : index + 1], Decimal("0")) / Decimal("5")
            slow = sum(closes[index - 19 : index + 1], Decimal("0")) / Decimal("20")
            prior_fast = sum(closes[index - 5 : index], Decimal("0")) / Decimal("5")
            prior_slow = sum(closes[index - 20 : index], Decimal("0")) / Decimal("20")
            next_open = rows[index + 1].open if index + 1 < len(rows) else None

            if position == 0 and fast > slow:
                eligible += 1
                if next_open is not None:
                    size = size_contracts(
                        entry_price=next_open,
                        stop_points=stop_points,
                        point_value_krw=point_value_krw,
                        risk_budget_krw=risk_budget_krw,
                    )
                    if size == 0:
                        zero_sized += 1
                    else:
                        position = size
                        entry_price = next_open
                        entries += 1
            elif position and fast <= slow and prior_fast > prior_slow:
                if next_open is not None and entry_price is not None:
                    gross += (next_open - entry_price) * position
                    exits += 1
                    position = 0
                    entry_price = None

        if position and entry_price is not None:
            gross += (rows[-1].close - entry_price) * position
            exits += 1

        expected_minutes = 420 if scope.session_segment == "FUT_DAY" else 720
        contiguous = all(
            later.time_utc - earlier.time_utc == timedelta(minutes=1)
            for earlier, later in zip(rows, rows[1:], strict=False)
        )
        complete = len(rows) == expected_minutes and contiguous
        net = None
        if complete and cost_per_side_points is not None:
            net = gross - cost_per_side_points * Decimal(entries + exits)
        results.append(
            SessionScore(
                session_date=scope.session_date.isoformat(),
                symbol=scope.symbol,
                session_segment=scope.session_segment,
                status="SCORED" if complete else "INSUFFICIENT",
                bars=len(rows),
                complete=complete,
                eligible_signals=eligible,
                entries=entries,
                exits=exits,
                zero_sized_entries=zero_sized,
                gross_points=str(gross) if complete else None,
                net_points=None if net is None else str(net),
                roll_states=tuple(sorted({bar.roll_state for bar in rows})),
                carry_study="not studied",
            )
        )
    return results


def roll_carry_status(
    front_times: set[datetime],
    next_times: set[datetime],
    measured_cost_points: Decimal | None,
) -> str:
    """Carry is eligible only with overlapping timestamps and measured cost."""
    if not (front_times & next_times) or measured_cost_points is None:
        return "not studied"
    if measured_cost_points < 0:
        raise ValueError("measured roll cost must be non-negative")
    return "eligible; study not run"
