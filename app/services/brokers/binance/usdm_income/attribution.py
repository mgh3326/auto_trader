"""Pure attribution and per-position summaries for USD-M demo income (hk 7369).

No I/O, no broker, no database: income entries (``FuturesDemoIncomeEntry``
from the futures demo client) or stored rows (``IncomeRecord``) are matched
against ``HoldingWindow`` values and reduced to signed per-position totals.
The window is half-open ``[entered_at, exit_at)``; a ``None`` ``exit_at`` is
open-ended. When two windows could contain a row (same symbol, overlapping —
a data anomaly), the window with the latest ``entered_at`` wins
deterministically.

Attribution is computed against the windows the caller passes *now*: stored
rows keep their first-observation ``signal_key``/``attribution`` columns as
raw evidence, but every report re-derives attribution from current proven
windows, so a row collected before its fill was proven (or while an exit was
still undecided) is summarized correctly once the window exists — and never
rewritten, because the table is append-only.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import NamedTuple

from app.services.brokers.binance.futures_demo.dto import FuturesDemoIncomeEntry

from .types import (
    HoldingWindow,
    IncomeFact,
    IncomeRecord,
    IncomeSummary,
    PositionIncomeSummary,
    UnattributedIncome,
    income_time_ms_to_dt,
)


class AttributedEntry(NamedTuple):
    entry: FuturesDemoIncomeEntry
    signal_key: str | None
    attribution: str


def _match_window(
    symbol: str, income_time: datetime, windows: Sequence[HoldingWindow]
) -> HoldingWindow | None:
    best: HoldingWindow | None = None
    for window in windows:
        if window.symbol != symbol or window.entered_at is None:
            continue
        if income_time < window.entered_at:
            continue
        if window.exit_at is not None and income_time >= window.exit_at:
            continue
        if best is None or window.entered_at > best.entered_at:
            best = window
    return best


def _claim(
    symbol: str | None, income_time: datetime, windows: Sequence[HoldingWindow]
) -> tuple[str | None, str]:
    if symbol is None:
        return None, "no_symbol"
    best = _match_window(symbol, income_time, windows)
    if best is None:
        return None, "no_window"
    return best.signal_key, "matched"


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
    return _claim(entry.symbol, income_time_ms_to_dt(entry.time_ms), windows)


def attribute_stored(
    symbol: str | None, income_time: datetime, windows: Sequence[HoldingWindow]
) -> tuple[str | None, str]:
    """``attribute_entry`` for a stored row's provider symbol + ``income_time``.

    Read-time attribution: callers re-derive the claim against the windows
    proven *now* rather than trusting the append-only first observation.
    """
    return _claim(symbol, income_time, windows)


def attribute_entries(
    entries: Sequence[FuturesDemoIncomeEntry], windows: Sequence[HoldingWindow]
) -> tuple[AttributedEntry, ...]:
    return tuple(
        AttributedEntry(entry, *attribute_entry(entry, windows)) for entry in entries
    )


def attribute_records(
    records: Sequence[IncomeRecord], windows: Sequence[HoldingWindow]
) -> tuple[IncomeFact, ...]:
    """Re-attribute stored rows against current windows into summary facts."""
    facts: list[IncomeFact] = []
    for record in records:
        signal_key, attribution = attribute_stored(
            record.symbol, record.income_time, windows
        )
        facts.append(
            IncomeFact(
                signal_key=signal_key,
                attribution=attribution,
                income_type=record.income_type,
                income=record.income,
                income_time=record.income_time,
                symbol=record.symbol,
                asset=record.asset,
            )
        )
    return tuple(facts)


def _fact_of(attributed: AttributedEntry) -> IncomeFact:
    return IncomeFact(
        signal_key=attributed.signal_key,
        attribution=attributed.attribution,
        income_type=attributed.entry.income_type,
        income=attributed.entry.income,
        income_time=income_time_ms_to_dt(attributed.entry.time_ms),
        symbol=attributed.entry.symbol,
        asset=attributed.entry.asset,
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


def _rows_by_type(facts: Sequence[IncomeFact]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for fact in facts:
        counts[fact.income_type] = counts.get(fact.income_type, 0) + 1
    return counts


def _position_summary(
    signal_key: str,
    asset: str,
    facts: Sequence[IncomeFact],
    window: HoldingWindow | None,
) -> PositionIncomeSummary:
    times = [fact.income_time for fact in facts]
    return PositionIncomeSummary(
        signal_key=signal_key,
        asset=asset,
        symbol=window.symbol if window is not None else (facts[0].symbol or ""),
        side=window.side if window is not None else "",
        entered_at=window.entered_at if window is not None else min(times),
        exit_at=window.exit_at if window is not None else None,
        funding_fee=_sum_type(facts, "FUNDING_FEE"),
        commission=_sum_type(facts, "COMMISSION"),
        realized_pnl=_sum_type(facts, "REALIZED_PNL"),
        row_count=len(facts),
        rows_by_type=_rows_by_type(facts),
        first_income_time=min(times),
        last_income_time=max(times),
    )


def _unattributed_summary(
    reason: str, symbol: str | None, asset: str, facts: Sequence[IncomeFact]
) -> UnattributedIncome:
    return UnattributedIncome(
        reason=reason,
        symbol=symbol,
        asset=asset,
        rows=len(facts),
        funding_fee=_sum_type(facts, "FUNDING_FEE"),
        commission=_sum_type(facts, "COMMISSION"),
        realized_pnl=_sum_type(facts, "REALIZED_PNL"),
        rows_by_type=_rows_by_type(facts),
    )


def summarize_positions(
    facts: Sequence[IncomeFact], windows: Sequence[HoldingWindow]
) -> IncomeSummary:
    """Group income facts into per-position totals plus unattributed buckets.

    ``facts`` may come from freshly attributed entries (pre-insert), from
    stored rows re-attributed at read time (``attribute_records``), or from
    ``IncomeRecord.fact()`` — the projection is identical, so dry-run,
    committed and gate evidence summarize the same way. Amounts are grouped
    by ``(signal_key, asset)`` / ``(reason, symbol, asset)`` so different
    provider denominations are never summed together.
    """
    window_by_key = {window.signal_key: window for window in windows}
    per_signal: dict[tuple[str, str], list[IncomeFact]] = {}
    unattributed: dict[tuple[str, str | None, str], list[IncomeFact]] = {}
    for fact in facts:
        if fact.signal_key is not None:
            per_signal.setdefault((fact.signal_key, fact.asset), []).append(fact)
        else:
            unattributed.setdefault(
                (fact.attribution, fact.symbol, fact.asset), []
            ).append(fact)
    positions = tuple(
        _position_summary(key, asset, group, window_by_key.get(key))
        for (key, asset), group in sorted(per_signal.items())
    )
    unattributed_rows = tuple(
        _unattributed_summary(reason, symbol, asset, group)
        for (reason, symbol, asset), group in sorted(
            unattributed.items(),
            key=lambda item: (item[0][0], item[0][1] or "", item[0][2]),
        )
    )
    return IncomeSummary(
        positions=positions,
        unattributed=unattributed_rows,
        total_rows=len(facts),
    )
