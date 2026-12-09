"""Offline calculation over normalized Quantus signals and settled XKRX data."""

import gzip
import json
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from math import isfinite
from pathlib import Path
from random import Random
from statistics import mean, median, quantiles
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
HORIZONS = (1, 5, 20)
COSTS = (0.0045, 0.0025)


@dataclass(frozen=True)
class Signal:
    symbol: str
    close_date: date
    built_at: datetime | None
    badges: tuple[str, ...]
    rs: float | None
    digest_date: date | None = None


@dataclass(frozen=True)
class Session:
    closes_at: datetime
    active_stocks: frozenset[str]
    official_closes: dict[str, float]
    # Symbols whose return from the preceding session is not comparable
    # because of an action or incomplete action coverage.
    unadjusted_actions: frozenset[str] = frozenset()
    temperature_bucket: str | None = None


@dataclass(frozen=True)
class Summary:
    events: int
    dates: int
    unmeasured: int
    baseline_unmeasured_members: int
    mean_net_excess: float | None
    median_net_excess: float | None
    win_rate: float | None
    interval: tuple[float, float] | None


def read_signals(
    path: Path, published_by_digest: dict[date, datetime]
) -> tuple[list[Signal], int]:
    """Load KR rows and count reconstructed rows with no verified build time."""
    with gzip.open(path, "rt", encoding="utf-8") as stream:
        digests = json.load(stream)["digests"]
    signals = []
    excluded_backfilled = 0
    for day, digest in sorted(digests.items()):
        digest_date = date.fromisoformat(day)
        built_at = published_by_digest.get(digest_date)
        for row in digest["rows"]:
            if row["country"] != "KR":
                continue
            if digest.get("backfilled") and built_at is None:
                excluded_backfilled += 1
                continue
            signals.append(
                Signal(
                    symbol=row["code"],
                    close_date=date.fromisoformat(digest["close_dates"]["KR"]),
                    built_at=built_at,
                    badges=tuple(row["badges"]),
                    rs=row["rs"],
                    digest_date=digest_date,
                )
            )
    return signals, excluded_backfilled


def entry_index(signal: Signal, session_closes: list[datetime]) -> int:
    available_at = signal.built_at
    if available_at is None:
        available_at = datetime.combine(
            max(
                signal.close_date + timedelta(days=1),
                signal.digest_date or signal.close_date,
            )
            + timedelta(days=1),
            time.min,
            KST,
        )
    if available_at.utcoffset() is None:
        raise ValueError("publication time must include an offset")
    return bisect_right(session_closes, available_at)


def stock_return(
    symbol: str, entry: Session, exit_session: Session, actions: set[str]
) -> float | None:
    before = entry.official_closes.get(symbol)
    after = exit_session.official_closes.get(symbol)
    if symbol in actions or before is None or after is None:
        return None
    if not (isfinite(before) and isfinite(after) and before > 0 and after > 0):
        return None
    return after / before - 1


def summarize(
    dates: dict[date, list[float | None]], cost: float, baseline_missing: int
) -> Summary:
    net_by_date = [
        [excess - cost for excess in events if excess is not None]
        for events in dates.values()
    ]
    daily_means = [mean(values) for values in net_by_date if values]
    measured = [value for values in net_by_date for value in values]
    interval = None
    if len(daily_means) >= 2:
        rng = Random(8612)
        n_dates = len(daily_means)
        draws = [
            sum(rng.choices(daily_means, k=n_dates)) / n_dates for _ in range(10_000)
        ]
        cutoffs = quantiles(draws, n=40, method="inclusive")
        interval = cutoffs[0], cutoffs[-1]
    events = sum(map(len, dates.values()))
    return Summary(
        events=events,
        dates=len(daily_means),
        unmeasured=events - len(measured),
        baseline_unmeasured_members=baseline_missing,
        mean_net_excess=mean(daily_means) if measured else None,
        median_net_excess=median(measured) if measured else None,
        win_rate=sum(value > 0 for value in measured) / len(measured)
        if measured
        else None,
        interval=interval,
    )


def study(
    signals: list[Signal], sessions: list[Session], settled_at: datetime
) -> dict[tuple[str, int, float], Summary]:
    """Use the complete ordered XKRX calendar, including sessions with missing bars."""
    closes = [session.closes_at for session in sessions]
    if any(close.utcoffset() is None for close in [*closes, settled_at]):
        raise ValueError("settlement cutoff and session closes must include offsets")
    if any(left >= right for left, right in zip(closes, closes[1:], strict=False)):
        raise ValueError("sessions must be strictly increasing")
    settled = bisect_right(closes, settled_at)
    windows: dict[tuple[int, int], tuple[set[str], float | None, int]] = {}
    grouped: dict[tuple[str, int], dict[date, list[float | None]]] = defaultdict(
        lambda: defaultdict(list)
    )
    missing: dict[tuple[str, int], dict[date, int]] = defaultdict(dict)
    for signal in signals:
        start = entry_index(signal, closes)
        if start >= settled:
            continue
        entry = sessions[start]
        day = entry.closes_at.astimezone(KST).date()
        groups = {f"badge/{badge}" for badge in signal.badges}
        if signal.rs is not None and isfinite(signal.rs):
            groups.add("rs/≥90" if signal.rs >= 90 else "rs/<90")
        if entry.temperature_bucket is not None:
            groups.add(f"temperature/{entry.temperature_bucket}")
        for horizon in HORIZONS:
            end = start + horizon
            if end >= settled:
                continue
            if (start, end) not in windows:
                exit_session = sessions[end]
                actions = set().union(
                    *(
                        session.unadjusted_actions
                        for session in sessions[start + 1 : end + 1]
                    )
                )
                available = [
                    result
                    for symbol in entry.active_stocks
                    if (result := stock_return(symbol, entry, exit_session, actions))
                    is not None
                ]
                windows[start, end] = (
                    actions,
                    mean(available) if available else None,
                    len(entry.active_stocks) - len(available),
                )
            actions, baseline, missing_members = windows[start, end]
            result = stock_return(signal.symbol, entry, sessions[end], actions)
            excess = (
                result - baseline
                if result is not None and baseline is not None
                else None
            )
            for group in sorted(groups):
                grouped[group, horizon][day].append(excess)
                missing[group, horizon][day] = missing_members
    return {
        (group, horizon, cost): summarize(
            dates, cost, sum(missing[group, horizon].values())
        )
        for (group, horizon), dates in grouped.items()
        for cost in COSTS
    }
