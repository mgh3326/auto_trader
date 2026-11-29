"""Pure candidate, sector-rank and A/B/C evaluation engine.

The candidate generator is held identical to the fixed hk 7299 KRX generator:
complete 09:00–09:14 bars, top 20 by traded value, breakout/pullback split.
This module uses only caller-supplied rows and has no database or network path.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from research.kr_disclosure_hold.market import (
    DayFeature,
)
from research.kr_disclosure_hold.market import (
    MinuteBar as CandidateMinuteBar,
)
from research.kr_disclosure_hold.market import (
    compute_day_features as shared_day_features,
)
from research.kr_disclosure_hold.market import (
    select_candidates as shared_select_candidates,
)
from research.kr_disclosure_hold.spec import KST
from research.kr_sector_rs.spec import (
    ARM_A,
    ARM_B,
    ARM_C,
    ENTRY_MINUTE,
    EXIT_MINUTE,
    HORIZONS,
    LEGS,
    MIN_SECTOR_MEMBERS,
    ROUND_TRIP_COST,
    SMA_DAYS,
    TOP_THIRD_DENOMINATOR,
)


@dataclass(frozen=True)
class DailyBar:
    day: date
    symbol: str
    close: Decimal
    first_received_at: datetime | None


@dataclass(frozen=True)
class SectorAssignment:
    symbol: str
    sector_id: int
    available_at: datetime | None


@dataclass(frozen=True)
class MinuteBar:
    day: date
    symbol: str
    start: time
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal
    value: Decimal | None
    retrieved_at: datetime


@dataclass(frozen=True)
class SymbolStrength:
    symbol: str
    sector_id: int
    returns: tuple[Decimal, Decimal, Decimal, Decimal]
    above_sma50: bool


@dataclass(frozen=True)
class SectorStrength:
    sector_id: int
    members: int
    returns: tuple[Decimal, Decimal, Decimal, Decimal]
    breadth_above_sma50: Decimal
    composite_score: Decimal
    rank: int
    sector_count: int

    @property
    def top_third(self) -> bool:
        return self.rank <= math.ceil(self.sector_count / TOP_THIRD_DENOMINATOR)


@dataclass(frozen=True)
class Fill:
    state: str
    entry: Decimal | None
    exit: Decimal | None
    net: Decimal | None


@dataclass(frozen=True)
class Candidate:
    day: date
    symbol: str
    leg: str
    traded_value: Decimal
    ret15: Decimal
    sector_id: int | None
    sector_rank: int | None
    sector_top_third: bool
    fill: Fill


@dataclass(frozen=True)
class StudyInputs:
    sessions: tuple[date, ...]
    sessions_with_next: tuple[date, ...]
    daily_bars: tuple[DailyBar, ...]
    assignments: tuple[SectorAssignment, ...]
    minute_bars: tuple[MinuteBar, ...]


def _percentile(values: Mapping[int, Decimal], key: int) -> Decimal:
    ordered = sorted(values.values())
    value = values[key]
    less = sum(item < value for item in ordered)
    equal = sum(item == value for item in ordered)
    if len(ordered) <= 1:
        return Decimal("0.5")
    return (Decimal(less) + (Decimal(equal) - 1) / 2) / Decimal(len(ordered) - 1)


def sector_strengths(
    *,
    decision_day: date,
    decision_at: datetime,
    daily_bars: Sequence[DailyBar],
    assignments: Sequence[SectorAssignment],
) -> tuple[dict[int, SectorStrength], dict[str, SymbolStrength]]:
    """Compute sectors using only prior-date closes first received by decision time."""
    by_symbol: dict[str, list[DailyBar]] = defaultdict(list)
    for bar in daily_bars:
        if (
            bar.day < decision_day
            and bar.first_received_at is not None
            and bar.first_received_at <= decision_at
        ):
            by_symbol[bar.symbol].append(bar)
    assignment_by_symbol = {
        row.symbol: row.sector_id
        for row in assignments
        if row.available_at is not None and row.available_at <= decision_at
    }
    members: dict[int, list[SymbolStrength]] = defaultdict(list)
    symbols: dict[str, SymbolStrength] = {}
    required = max(horizon for _, horizon in HORIZONS) + 1
    for symbol, rows in by_symbol.items():
        sector_id = assignment_by_symbol.get(symbol)
        closes = [row.close for row in sorted(rows, key=lambda row: row.day)]
        if sector_id is None or len(closes) < required:
            continue
        returns = tuple(
            closes[-1] / closes[-1 - horizon] - Decimal(1) for _, horizon in HORIZONS
        )
        trailing = closes[-(SMA_DAYS + 1) : -1]
        if len(trailing) != SMA_DAYS:
            continue
        strength = SymbolStrength(
            symbol=symbol,
            sector_id=sector_id,
            returns=returns,  # type: ignore[arg-type]
            above_sma50=closes[-1] > sum(trailing, Decimal(0)) / Decimal(SMA_DAYS),
        )
        symbols[symbol] = strength
        members[sector_id].append(strength)

    raw: dict[int, tuple[int, tuple[Decimal, Decimal, Decimal, Decimal], Decimal]] = {}
    for sector_id, rows in members.items():
        if len(rows) < MIN_SECTOR_MEMBERS:
            continue
        means = tuple(
            sum((row.returns[index] for row in rows), Decimal(0)) / Decimal(len(rows))
            for index in range(4)
        )
        breadth = Decimal(sum(row.above_sma50 for row in rows)) / Decimal(len(rows))
        raw[sector_id] = (len(rows), means, breadth)  # type: ignore[assignment]
    if not raw:
        return {}, {}

    component_values: list[dict[int, Decimal]] = [
        {sector_id: body[1][i] for sector_id, body in raw.items()} for i in range(4)
    ]
    component_values.append({sector_id: body[2] for sector_id, body in raw.items()})
    scores = {
        sector_id: sum(
            (_percentile(values, sector_id) for values in component_values), Decimal(0)
        )
        / Decimal(5)
        for sector_id in raw
    }
    ordered = sorted(raw, key=lambda sector_id: (-scores[sector_id], sector_id))
    count = len(ordered)
    result = {
        sector_id: SectorStrength(
            sector_id=sector_id,
            members=raw[sector_id][0],
            returns=raw[sector_id][1],
            breadth_above_sma50=raw[sector_id][2],
            composite_score=scores[sector_id],
            rank=rank,
            sector_count=count,
        )
        for rank, sector_id in enumerate(ordered, start=1)
    }
    return result, symbols


def day_features(
    day: date, bars: Sequence[MinuteBar], decision_at: datetime
) -> dict[str, DayFeature]:
    """Use 7299's shared generator on bars whose minute ends by the decision."""
    by_symbol: dict[str, list[CandidateMinuteBar]] = defaultdict(list)
    for bar in bars:
        bar_end = datetime.combine(day, bar.start, tzinfo=KST) + timedelta(minutes=1)
        if bar.day == day and bar_end <= decision_at:
            by_symbol[bar.symbol].append(
                CandidateMinuteBar(
                    symbol=bar.symbol,
                    start_utc=datetime.combine(day, bar.start, tzinfo=KST).astimezone(
                        ZoneInfo("UTC")
                    ),
                    open=bar.open,
                    high=bar.high,
                    low=bar.low,
                    close=bar.close,
                    volume=bar.volume,
                    value=bar.value,
                )
            )
    return shared_day_features(day, by_symbol)


def select_candidates(features: Mapping[str, DayFeature]) -> dict[str, list[str]]:
    """Use the shared 7299 top-N and breakout/pullback split."""
    return shared_select_candidates(features)


def _fill(
    day: date,
    symbol: str,
    bars_by_key: Mapping[tuple[date, str, time], MinuteBar],
    next_day: date | None,
) -> Fill:
    entry = bars_by_key.get((day, symbol, time(*ENTRY_MINUTE)))
    if entry is None or entry.volume <= 0:
        return Fill("no_entry_bar", None, None, None)
    if next_day is None:
        return Fill("no_next_session", None, None, None)
    exit_bar = bars_by_key.get((next_day, symbol, time(*EXIT_MINUTE)))
    if exit_bar is None or exit_bar.volume <= 0:
        return Fill("no_exit_bar", entry.high, None, None)
    return Fill(
        "filled",
        entry.high,
        exit_bar.low,
        exit_bar.low / entry.high - 1 - ROUND_TRIP_COST,
    )


def _next_sessions(inputs: StudyInputs) -> dict[date, date]:
    return dict(
        zip(inputs.sessions_with_next, inputs.sessions_with_next[1:], strict=False)
    )


def _mean(values: Sequence[Decimal]) -> Decimal | None:
    return sum(values, Decimal(0)) / Decimal(len(values)) if values else None


def _max_drawdown(daily_returns: Sequence[Decimal]) -> Decimal:
    equity = peak = Decimal(1)
    worst = Decimal(0)
    for daily in daily_returns:
        equity *= Decimal(1) + daily
        peak = max(peak, equity)
        if peak:
            worst = min(worst, equity / peak - Decimal(1))
    return worst


def _metrics(rows: Sequence[Candidate], sessions: Sequence[date]) -> dict[str, object]:
    entered = [row for row in rows if row.fill.net is not None]
    by_day: dict[date, list[Decimal]] = defaultdict(list)
    by_year: dict[str, dict[str, int]] = defaultdict(
        lambda: {"entries": 0, "positive": 0, "negative": 0}
    )
    for row in entered:
        assert row.fill.net is not None
        by_day[row.day].append(row.fill.net)
        year = str(row.day.year)
        by_year[year]["entries"] += 1
        by_year[year]["positive"] += row.fill.net > 0
        by_year[year]["negative"] += row.fill.net < 0
    daily = [_mean(by_day[day]) or Decimal(0) for day in sessions]
    equity = Decimal(1)
    for value in daily:
        equity *= Decimal(1) + value
    nets = [row.fill.net for row in entered if row.fill.net is not None]
    return {
        "candidates": len(rows),
        "entries": len(entered),
        "no_entry_bar": sum(row.fill.state == "no_entry_bar" for row in rows),
        "no_exit_bar": sum(row.fill.state == "no_exit_bar" for row in rows),
        "mean_trade_net": None if not nets else str(_mean(nets)),
        "positive_signals": sum(value > 0 for value in nets),
        "wrong_signals_negative_net": sum(value < 0 for value in nets),
        "net_compounded_return": str(equity - Decimal(1)),
        "max_drawdown": str(_max_drawdown(daily)),
        "non_entry_sessions": sum(day not in by_day for day in sessions),
        "daily_mean_net": str(_mean(daily)),
        "per_year": dict(sorted(by_year.items())),
    }


def run_study(inputs: StudyInputs) -> dict[str, object]:
    """Build fixed candidates, sector features and equal-conditions A/B/C metrics."""
    bars_by_day_symbol: dict[date, dict[str, list[MinuteBar]]] = defaultdict(
        lambda: defaultdict(list)
    )
    bars_by_key = {(bar.day, bar.symbol, bar.start): bar for bar in inputs.minute_bars}
    for bar in inputs.minute_bars:
        bars_by_day_symbol[bar.day][bar.symbol].append(bar)
    assignments = inputs.assignments
    next_by_day = _next_sessions(inputs)
    all_candidates: list[Candidate] = []
    feature_coverage: dict[str, object] = {}
    sector_snapshots: dict[str, object] = {}

    for day in inputs.sessions:
        decision_at = datetime.combine(day, time(9, 15), tzinfo=ZoneInfo("Asia/Seoul"))
        sectors, symbol_strengths = sector_strengths(
            decision_day=day,
            decision_at=decision_at,
            daily_bars=inputs.daily_bars,
            assignments=assignments,
        )
        daybars = [bar for rows in bars_by_day_symbol[day].values() for bar in rows]
        features = day_features(day, daybars, decision_at)
        selected = select_candidates(features)
        sector_snapshots[day.isoformat()] = {
            str(sector_id): {
                "members": item.members,
                "returns": [str(value) for value in item.returns],
                "breadth_above_sma50": str(item.breadth_above_sma50),
                "composite_score": str(item.composite_score),
                "rank": item.rank,
                "top_third": item.top_third,
            }
            for sector_id, item in sectors.items()
        }
        feature_coverage[day.isoformat()] = {
            "ranked_sectors": len(sectors),
            "symbols_with_strength": len(symbol_strengths),
            "opening_symbols": len(features),
        }
        next_day = next_by_day.get(day)
        for leg in LEGS:
            for symbol in selected[leg]:
                feature = features[symbol]
                if feature.tv15 is None or feature.ret15 is None:
                    continue
                strength = symbol_strengths.get(symbol)
                sector = sectors.get(strength.sector_id) if strength else None
                fill = _fill(day, symbol, bars_by_key, next_day)
                all_candidates.append(
                    Candidate(
                        day=day,
                        symbol=symbol,
                        leg=leg,
                        traded_value=feature.tv15,
                        ret15=feature.ret15,
                        sector_id=strength.sector_id if strength else None,
                        sector_rank=sector.rank if sector else None,
                        sector_top_third=bool(sector and sector.top_third),
                        fill=fill,
                    )
                )

    if not any(body["ranked_sectors"] for body in feature_coverage.values()):
        return {
            "status": "sector_features_unavailable",
            "reason": "no point-in-time daily bars and sector assignments qualify in the design window",
            "sessions": len(inputs.sessions),
            "ranked_sector_sessions": 0,
            "candidate_counts": {
                leg: sum(row.leg == leg for row in all_candidates) for leg in LEGS
            },
            "legs": {},
            "daily_feature_coverage": feature_coverage,
            "sector_snapshots": sector_snapshots,
        }

    report_legs: dict[str, object] = {}
    for leg in LEGS:
        candidates = [row for row in all_candidates if row.leg == leg]
        filled = [row for row in candidates if row.fill.net is not None]
        by_day: dict[date, list[Candidate]] = defaultdict(list)
        for row in filled:
            by_day[row.day].append(row)
        arm_rows: dict[str, list[Candidate]] = {ARM_A: filled, ARM_B: [], ARM_C: []}
        for _day, day_rows in by_day.items():
            sector_removed = [row for row in day_rows if not row.sector_top_third]
            arm_rows[ARM_B].extend(row for row in day_rows if row.sector_top_third)
            matched_remove = min(len(sector_removed), len(day_rows))
            # Candidate-day return is the fixed price-only matching signal.
            weakest = sorted(day_rows, key=lambda row: (row.ret15, row.symbol))[
                :matched_remove
            ]
            remove_ids = {(row.day, row.symbol) for row in weakest}
            arm_rows[ARM_C].extend(
                row for row in day_rows if (row.day, row.symbol) not in remove_ids
            )
        removed = [row for row in filled if not row.sector_top_third]
        report_legs[leg] = {
            "arms": {
                arm: _metrics(
                    sorted(rows, key=lambda row: (row.day, row.symbol)), inputs.sessions
                )
                for arm, rows in arm_rows.items()
            },
            "candidate_count": len(candidates),
            "filled_count": len(filled),
            "unknown_sector_rank": sum(row.sector_rank is None for row in filled),
            "sector_filtered": len(removed),
            "sector_removed_losses_avoided": str(
                -sum(
                    (
                        row.fill.net
                        for row in removed
                        if row.fill.net is not None and row.fill.net < 0
                    ),
                    Decimal(0),
                )
            ),
            "sector_removed_gains_missed": str(
                sum(
                    (
                        row.fill.net
                        for row in removed
                        if row.fill.net is not None and row.fill.net > 0
                    ),
                    Decimal(0),
                )
            ),
            "sector_removed_wrong_signals": sum(
                row.fill.net is not None and row.fill.net < 0 for row in removed
            ),
            "sector_removed_missed_winners": sum(
                row.fill.net is not None and row.fill.net > 0 for row in removed
            ),
            "per_year_candidate_filled_filtered": _year_counts(candidates),
        }

    return {
        "status": "scored",
        "sessions": len(inputs.sessions),
        "legs": report_legs,
        "daily_feature_coverage": feature_coverage,
        "sector_snapshots": sector_snapshots,
        "candidate_rows": [
            {
                "day": row.day.isoformat(),
                "symbol": row.symbol,
                "leg": row.leg,
                "traded_value": str(row.traded_value),
                "ret15": str(row.ret15),
                "sector_id": row.sector_id,
                "sector_rank": row.sector_rank,
                "sector_top_third": row.sector_top_third,
                "fill_state": row.fill.state,
                "net": None if row.fill.net is None else str(row.fill.net),
            }
            for row in all_candidates
        ],
    }


def _year_counts(rows: Sequence[Candidate]) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = defaultdict(
        lambda: {"candidates": 0, "filled": 0, "sector_filtered": 0, "entries_B": 0}
    )
    for row in rows:
        body = out[str(row.day.year)]
        body["candidates"] += 1
        body["filled"] += row.fill.net is not None
        body["sector_filtered"] += row.fill.net is not None and not row.sector_top_third
        body["entries_B"] += row.fill.net is not None and row.sector_top_third
    return dict(sorted(out.items()))
