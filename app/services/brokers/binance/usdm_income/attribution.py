"""Pure attribution and per-position summaries for USD-M demo income (hk 7369).

No I/O, no broker, no database: income entries (``FuturesDemoIncomeEntry``
from the futures demo client) are matched against ``HoldingWindow`` values
and reduced to signed per-position totals. The window is half-open
``[entered_at, exit_at)``; a ``None`` ``exit_at`` is open-ended. When two
windows could contain a row (same symbol, overlapping — a data anomaly),
the window with the latest ``entered_at`` wins deterministically.
"""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal
from typing import NamedTuple

from app.services.brokers.binance.futures_demo.dto import FuturesDemoIncomeEntry

from .types import (
    HoldingWindow,
    IncomeFact,
    IncomeSummary,
    PositionIncomeSummary,
    UnattributedIncome,
    income_time_ms_to_dt,
)


class AttributedEntry(NamedTuple):
    entry: FuturesDemoIncomeEntry
    signal_key: str | None
    attribution: str


def attribute_entry(
    entry: FuturesDemoIncomeEntry, windows: Sequence[HoldingWindow]
) -> tuple[str | None, str]:
    """Return ``(signal_key, attribution)`` for one income entry.

    ``no_symbol`` — the provider sent no symbol (account-level flow).
    ``no_window`` — a symbol is present but no holding window contains the
    row's ``time`` (income outside every proven holding, e.g. the gap between
    an exit decision and the final close fill, or a symbol this lane never
    held). ``matched`` — exactly one window claim (latest ``entered_at`` on
    overlap).
    """
    if entry.symbol is None:
        return None, "no_symbol"
    income_time = income_time_ms_to_dt(entry.time_ms)
    best: HoldingWindow | None = None
    for window in windows:
        if window.symbol != entry.symbol or window.entered_at is None:
            continue
        if income_time < window.entered_at:
            continue
        if window.exit_at is not None and income_time >= window.exit_at:
            continue
        if best is None or window.entered_at > best.entered_at:
            best = window
    if best is None:
        return None, "no_window"
    return best.signal_key, "matched"


def attribute_entries(
    entries: Sequence[FuturesDemoIncomeEntry], windows: Sequence[HoldingWindow]
) -> tuple[AttributedEntry, ...]:
    return tuple(
        AttributedEntry(entry, *attribute_entry(entry, windows)) for entry in entries
    )


def _fact_of(attributed: AttributedEntry) -> IncomeFact:
    return IncomeFact(
        signal_key=attributed.signal_key,
        attribution=attributed.attribution,
        income_type=attributed.entry.income_type,
        income=attributed.entry.income,
        income_time=income_time_ms_to_dt(attributed.entry.time_ms),
        symbol=attributed.entry.symbol,
    )


def facts_of_entries(
    attributed: Sequence[AttributedEntry],
) -> tuple[IncomeFact, ...]:
    return tuple(_fact_of(item) for item in attributed)


def _sum_type(facts: Sequence[IncomeFact], income_type: str) -> Decimal:
    return sum(
        (fact.income for fact in facts if fact.income_type == income_type),
        Decimal(0),
    )


def _position_summary(
    signal_key: str,
    facts: Sequence[IncomeFact],
    window: HoldingWindow | None,
) -> PositionIncomeSummary:
    times = [fact.income_time for fact in facts]
    return PositionIncomeSummary(
        signal_key=signal_key,
        symbol=window.symbol if window is not None else (facts[0].symbol or ""),
        side=window.side if window is not None else "",
        entered_at=window.entered_at if window is not None else min(times),
        exit_at=window.exit_at if window is not None else None,
        funding_fee=_sum_type(facts, "FUNDING_FEE"),
        commission=_sum_type(facts, "COMMISSION"),
        realized_pnl=_sum_type(facts, "REALIZED_PNL"),
        row_count=len(facts),
        first_income_time=min(times),
        last_income_time=max(times),
    )


def _unattributed_summary(
    reason: str, symbol: str | None, facts: Sequence[IncomeFact]
) -> UnattributedIncome:
    return UnattributedIncome(
        reason=reason,
        symbol=symbol,
        rows=len(facts),
        funding_fee=_sum_type(facts, "FUNDING_FEE"),
        commission=_sum_type(facts, "COMMISSION"),
        realized_pnl=_sum_type(facts, "REALIZED_PNL"),
    )


def summarize_positions(
    facts: Sequence[IncomeFact], windows: Sequence[HoldingWindow]
) -> IncomeSummary:
    """Group income facts into per-position totals plus unattributed buckets.

    ``facts`` may come from freshly attributed entries (pre-insert) or from
    stored rows (``IncomeRecord.fact()``) — the projection is identical, so
    dry-run and committed evidence summarize the same way.
    """
    window_by_key = {window.signal_key: window for window in windows}
    per_signal: dict[str, list[IncomeFact]] = {}
    unattributed: dict[tuple[str, str | None], list[IncomeFact]] = {}
    for fact in facts:
        if fact.signal_key is not None:
            per_signal.setdefault(fact.signal_key, []).append(fact)
        else:
            unattributed.setdefault((fact.attribution, fact.symbol), []).append(fact)
    positions = tuple(
        _position_summary(key, group, window_by_key.get(key))
        for key, group in sorted(per_signal.items())
    )
    unattributed_rows = tuple(
        _unattributed_summary(reason, symbol, group)
        for (reason, symbol), group in sorted(
            unattributed.items(), key=lambda item: (item[0][0], item[0][1] or "")
        )
    )
    return IncomeSummary(
        positions=positions,
        unattributed=unattributed_rows,
        total_rows=len(facts),
    )
