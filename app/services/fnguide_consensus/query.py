"""Read model: one symbol's latest consensus and its revision (hk 6508). Read-only.

``build_consensus_view`` is pure. ``read_latest_consensus`` only SELECTs, from
``consensus_estimates`` and ``collection_observations`` (hk 8730). MCP exposure is a
follow-up; nothing here is registered as a tool.

Revision semantics. A consensus figure is published with its value now (``current``)
and 1, 3 and 6 months and 1 year earlier. The view keeps the provider's column names
for those five (``VAL1``..``VAL5``, see ``LOOKBACK_COLUMN``) and the provider's own
label text (``source_label``), so its JSON is the one the earlier read model produced. ``vs_previous_day``
compares ``VAL1`` with the latest earlier stored consensus snapshot and reports
that snapshot's date, so a gap in collection stays visible. Deltas are exact
decimal strings; percentage is derived and rounded to 4 decimal places.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy import Numeric, cast, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.core.timezone import KST
from app.models.financial_data import (
    CollectionObservation,
    ConsensusEstimate,
    FinancialStatementConfirmation,
    FinancialStatementValue,
)
from app.models.fnguide import FnguideSnapshot, FnguideValue
from app.services.financial_data.legacy_visibility import legacy_cell_visible
from app.services.financial_data.providers import NAVER_SOURCE
from app.services.financial_data.writer import (
    DATASET_ESTIMATES,
    DATASET_STATEMENTS,
    SOURCE,
)

REVISION_ITEMS: tuple[str, ...] = ("목표주가", "EPS")

#: lookback -> the column name the read model has always used
LOOKBACK_COLUMN: dict[str, str] = {
    "current": "VAL1",
    "1m_ago": "VAL2",
    "3m_ago": "VAL3",
    "6m_ago": "VAL4",
    "1y_ago": "VAL5",
}
#: Finance / Invest page -> the categories of ``financial_statement_values`` it fills
PAGE_CATEGORIES: dict[str, tuple[str, ...]] = {
    "Invest": ("valuation_index", "dividend", "price_range"),
    "Finance": ("income", "balance", "cashflow"),
}
_VAL_RE = re.compile(r"VAL(\d+)")
_PCT_QUANT = Decimal("0.0001")


@dataclass(frozen=True)
class SnapshotMeta:
    symbol: str
    observed_date: date
    fetched_at: datetime
    source_url: str
    company_name: str | None
    status: str
    reason: str | None


@dataclass(frozen=True)
class ValueMeta:
    item_name: str
    unit: str | None
    digit: int | None
    column_key: str
    column_label: str | None
    value_text: str | None
    value_reason: str | None


@dataclass(frozen=True)
class PreviousDay:
    observed_date: date
    values: Sequence[ValueMeta]


def _col_order(key: str) -> tuple[int, str]:
    match = _VAL_RE.fullmatch(key)
    return (int(match.group(1)), key) if match else (10**6, key)


def _delta(current: str, base: str) -> dict[str, str | None]:
    diff = Decimal(current) - Decimal(base)
    if Decimal(base) == 0:
        pct: str | None = None
        pct_reason: str | None = "zero_base"
    else:
        pct = format((diff / Decimal(base) * 100).quantize(_PCT_QUANT), "f")
        pct_reason = None
    return {
        "delta": format(diff, "f"),
        "delta_pct": pct,
        "delta_pct_reason": pct_reason,
    }


def _cell(value: ValueMeta) -> dict[str, Any]:
    return {
        "column_key": value.column_key,
        "column_label": value.column_label,
        "value": value.value_text,
        "reason": value.value_reason,
    }


def _item_cells(values: Sequence[ValueMeta], item: str) -> dict[str, ValueMeta]:
    return {v.column_key: v for v in values if v.item_name == item}


def _revision(
    item: str, values: Sequence[ValueMeta], previous: PreviousDay | None
) -> dict[str, Any]:
    cells = _item_cells(values, item)
    current = cells.get("VAL1")
    current_text = current.value_text if current else None
    result: dict[str, Any] = {
        "current": {
            "column_label": current.column_label if current else None,
            "value": current_text,
            "reason": (current.value_reason if current else "column_absent"),
        },
        "vs_earlier": [],
        "vs_previous_day": None,
    }
    for key in sorted((k for k in cells if k != "VAL1"), key=_col_order):
        if not _VAL_RE.fullmatch(key):
            continue
        earlier = cells[key]
        entry: dict[str, Any] = {
            "column_key": key,
            "column_label": earlier.column_label,
            "earlier_value": earlier.value_text,
            "delta": None,
            "delta_pct": None,
            "reason": None,
        }
        if current_text is None:
            entry["reason"] = "current_missing"
        elif earlier.value_text is None:
            entry["reason"] = earlier.value_reason or "missing"
        else:
            entry.update(_delta(current_text, earlier.value_text))
        result["vs_earlier"].append(entry)

    if previous is not None:
        prev_cell = _item_cells(previous.values, item).get("VAL1")
        prev_entry: dict[str, Any] = {
            "observed_date": previous.observed_date.isoformat(),
            "value": prev_cell.value_text if prev_cell else None,
            "delta": None,
            "delta_pct": None,
            "reason": None,
        }
        if current_text is None:
            prev_entry["reason"] = "current_missing"
        elif prev_cell is None or prev_cell.value_text is None:
            prev_entry["reason"] = (
                prev_cell.value_reason if prev_cell else "column_absent"
            ) or "missing"
        else:
            prev_entry.update(_delta(current_text, prev_cell.value_text))
        result["vs_previous_day"] = prev_entry
    return result


def build_consensus_view(
    snapshot: SnapshotMeta,
    values: Sequence[ValueMeta],
    previous: PreviousDay | None,
) -> dict[str, Any]:
    items: dict[str, dict[str, Any]] = {}
    for value in sorted(values, key=lambda v: (v.item_name, _col_order(v.column_key))):
        item = items.setdefault(
            value.item_name,
            {
                "item": value.item_name,
                "unit": value.unit,
                "digit": value.digit,
                "columns": [],
            },
        )
        item["columns"].append(_cell(value))
    has_values = bool(items)
    revision = (
        {item: _revision(item, values, previous) for item in REVISION_ITEMS}
        if has_values
        else {}
    )
    return {
        "symbol": snapshot.symbol,
        "observed_date": snapshot.observed_date.isoformat(),
        "fetched_at": snapshot.fetched_at.isoformat(),
        "source_url": snapshot.source_url,
        "company_name": snapshot.company_name,
        "status": snapshot.status,
        "reason": snapshot.reason,
        "items": list(items.values()),
        "revision": revision,
    }


def _text(value: Decimal | None) -> str | None:
    return format(value, "f") if value is not None else None


def _to_value_meta(row: ConsensusEstimate) -> ValueMeta:
    return ValueMeta(
        item_name=row.metric,
        unit=row.unit,
        digit=row.digit,
        column_key=LOOKBACK_COLUMN[row.lookback],
        column_label=row.source_label,
        value_text=_text(row.value),
        value_reason=row.value_reason,
    )


def _observation_filters(page: str, symbol: str, source: str = SOURCE) -> list[Any]:
    dataset = DATASET_ESTIMATES if page == "Consensus" else DATASET_STATEMENTS
    return [
        CollectionObservation.source == source,
        CollectionObservation.dataset == dataset,
        CollectionObservation.page == page,
        CollectionObservation.symbol == symbol,
    ]


async def _latest_estimates(
    session: AsyncSession,
    symbol: str,
    observed_date: date,
    *,
    source: str = SOURCE,
    cutoff: datetime | None = None,
    metrics: Sequence[str] | None = None,
    lookbacks: Sequence[str] | None = None,
) -> list[ConsensusEstimate]:
    """The latest revision of every (metric, lookback) observed on ``observed_date``."""
    filters = [
        ConsensusEstimate.source == source,
        ConsensusEstimate.symbol == symbol,
        ConsensusEstimate.observed_date == observed_date,
    ]
    if cutoff is not None:
        filters.extend(
            (
                ConsensusEstimate.first_received_at < cutoff,
                ConsensusEstimate.created_at < cutoff,
            )
        )
    if metrics is not None:
        filters.append(ConsensusEstimate.metric.in_(metrics))
    if lookbacks is not None:
        filters.append(ConsensusEstimate.lookback.in_(lookbacks))
    rows = (
        (
            await session.execute(
                select(ConsensusEstimate)
                .where(*filters)
                .distinct(ConsensusEstimate.metric, ConsensusEstimate.lookback)
                .order_by(
                    ConsensusEstimate.metric,
                    ConsensusEstimate.lookback,
                    ConsensusEstimate.revision_seq.desc(),
                )
            )
        )
        .scalars()
        .all()
    )
    return list(rows)


async def _legacy_consensus(
    session: AsyncSession,
    symbol: str,
    through: date | None,
    cutoff: datetime | None,
    *,
    require_target: bool = False,
) -> dict[str, Any] | None:
    filters = [FnguideSnapshot.symbol == symbol, FnguideSnapshot.page == "Consensus"]
    if through is not None:
        filters.append(FnguideSnapshot.observed_date <= through)
    if cutoff is not None:
        filters.extend(
            (FnguideSnapshot.fetched_at < cutoff, FnguideSnapshot.created_at < cutoff)
        )
    visible = (
        text("true")
        if cutoff is None
        else text(
            legacy_cell_visible(
                "fnguide_values.xmin", "fnguide_snapshots.xmin", ":legacy_cutoff"
            )
        ).bindparams(legacy_cutoff=cutoff)
    )
    if require_target:
        filters.append(
            select(FnguideValue.id)
            .where(
                FnguideValue.snapshot_id == FnguideSnapshot.id,
                FnguideValue.section == "consensus",
                FnguideValue.item_name == "목표주가",
                FnguideValue.column_key == "VAL1",
                cast(FnguideValue.value_text, Numeric) > 0,
                visible,
            )
            .exists()
        )
    snaps = list(
        (
            await session.scalars(
                select(FnguideSnapshot)
                .where(*filters)
                .order_by(FnguideSnapshot.observed_date.desc())
                .limit(1)
            )
        ).all()
    )
    if not snaps:
        return None
    snap = snaps[0]

    async def cells(snapshot_id: int) -> list[ValueMeta]:
        rows = await session.scalars(
            select(FnguideValue)
            .join(FnguideSnapshot, FnguideSnapshot.id == FnguideValue.snapshot_id)
            .where(
                visible,
                FnguideValue.snapshot_id == snapshot_id,
                FnguideValue.section == "consensus",
                FnguideValue.column_key.in_(LOOKBACK_COLUMN.values()),
            )
        )
        return [
            ValueMeta(
                r.item_name,
                r.unit,
                r.digit,
                r.column_key,
                r.column_label,
                r.value_text,
                r.value_reason,
            )
            for r in rows
        ]

    prev = await session.scalar(
        select(FnguideSnapshot)
        .where(
            *filters,
            FnguideSnapshot.observed_date < snap.observed_date,
            FnguideSnapshot.status == "parsed",
        )
        .order_by(FnguideSnapshot.observed_date.desc())
        .limit(1)
    )
    meta = SnapshotMeta(
        snap.symbol,
        snap.observed_date,
        snap.fetched_at,
        snap.source_url,
        snap.company_name,
        snap.status,
        snap.reason,
    )
    previous = PreviousDay(prev.observed_date, await cells(prev.id)) if prev else None
    return build_consensus_view(meta, await cells(snap.id), previous)


async def read_latest_consensus(
    session: AsyncSession,
    symbol: str,
    *,
    through: date | None = None,
    cutoff: datetime | None = None,
    require_target: bool = False,
) -> dict[str, Any] | None:
    """Newest eligible observation of the preferred provider, with same-source revisions."""
    if cutoff is None and through is not None:
        cutoff = datetime.combine(through + timedelta(days=1), time.min, tzinfo=KST)
    for source in (NAVER_SOURCE, SOURCE):
        filters = _observation_filters("Consensus", symbol, source)
        if source == NAVER_SOURCE:
            filters.append(CollectionObservation.status == "parsed")
        if through is not None:
            filters.append(CollectionObservation.observed_date <= through)
        if cutoff is not None:
            filters.extend(
                (
                    CollectionObservation.fetched_at < cutoff,
                    CollectionObservation.created_at < cutoff,
                )
            )
        if require_target:
            target_filters = [
                ConsensusEstimate.source == source,
                ConsensusEstimate.symbol == symbol,
                ConsensusEstimate.observed_date == CollectionObservation.observed_date,
                ConsensusEstimate.metric == "목표주가",
                ConsensusEstimate.lookback == "current",
            ]
            if cutoff is not None:
                target_filters.extend(
                    (
                        ConsensusEstimate.first_received_at < cutoff,
                        ConsensusEstimate.created_at < cutoff,
                    )
                )
            target = (
                select(ConsensusEstimate.value)
                .where(*target_filters)
                .order_by(ConsensusEstimate.revision_seq.desc())
                .limit(1)
                .scalar_subquery()
            )
            filters.append(target > 0)
        snap = await session.scalar(
            select(CollectionObservation)
            .where(*filters)
            .order_by(CollectionObservation.observed_date.desc())
            .limit(1)
        )
        if snap is None:
            continue
        rows = await _latest_estimates(
            session, symbol, snap.observed_date, source=source, cutoff=cutoff
        )
        if source == NAVER_SOURCE and not any(row.value is not None for row in rows):
            continue
        prev_snap = await session.scalar(
            select(CollectionObservation)
            .where(
                *filters,
                CollectionObservation.status == "parsed",
                CollectionObservation.observed_date < snap.observed_date,
            )
            .order_by(CollectionObservation.observed_date.desc())
            .limit(1)
        )
        previous = None
        if prev_snap is not None:
            prev_rows = await _latest_estimates(
                session,
                symbol,
                prev_snap.observed_date,
                source=source,
                cutoff=cutoff,
                metrics=REVISION_ITEMS,
                lookbacks=("current",),
            )
            previous = PreviousDay(
                prev_snap.observed_date, [_to_value_meta(r) for r in prev_rows]
            )
        meta = SnapshotMeta(
            snap.symbol,
            snap.observed_date,
            snap.fetched_at,
            snap.source_url,
            snap.company_name,
            snap.status,
            snap.reason,
        )
        return build_consensus_view(meta, [_to_value_meta(r) for r in rows], previous)
    return await _legacy_consensus(
        session, symbol, through, cutoff, require_target=require_target
    )


async def _facts_as_of(
    session: AsyncSession, symbol: str, categories: Sequence[str], observed_date: date
) -> list[FinancialStatementValue]:
    """The value of every fact of ``categories`` as confirmed up to ``observed_date``.

    The latest confirming observation decides (its date, then its confirmation id), and
    the value is the immutable revision that confirmation names - never the highest
    revision number, so a later observation that saw an older value again stays the answer.
    """
    key = (
        FinancialStatementValue.category,
        FinancialStatementValue.account_code,
        FinancialStatementValue.account_name,
        FinancialStatementValue.account_group,
        FinancialStatementValue.qualifier,
        FinancialStatementValue.period_end,
        FinancialStatementValue.period_scope,
    )
    latest = (
        select(FinancialStatementValue)
        .join(
            FinancialStatementConfirmation,
            FinancialStatementConfirmation.value_id == FinancialStatementValue.id,
        )
        .join(
            CollectionObservation,
            CollectionObservation.id == FinancialStatementConfirmation.observation_id,
        )
        .where(
            FinancialStatementValue.source == SOURCE,
            FinancialStatementValue.symbol == symbol,
            FinancialStatementValue.category.in_(categories),
            CollectionObservation.observed_date <= observed_date,
        )
        .distinct(*key)
        .order_by(
            *key,
            CollectionObservation.observed_date.desc(),
            FinancialStatementConfirmation.id.desc(),
        )
    ).subquery()
    fact = aliased(FinancialStatementValue, latest)
    rows = (
        await session.scalars(
            select(fact).order_by(
                fact.category,
                fact.line_seq.nulls_last(),
                fact.account_name,
                fact.account_code,
                fact.account_group,
                fact.qualifier,
                fact.period_end,
                fact.period_scope,
            )
        )
    ).all()
    return list(rows)


async def read_latest_fundamentals(
    session: AsyncSession, symbol: str, through: date
) -> list[dict[str, Any]]:
    """Latest consensus view plus the Invest and Finance figures as of their observation."""
    consensus = await read_latest_consensus(session, symbol, through=through)
    items = [{"page": "Consensus", **consensus}] if consensus is not None else []
    for page, categories in PAGE_CATEGORIES.items():
        snap = (
            await session.execute(
                select(CollectionObservation)
                .where(
                    *_observation_filters(page, symbol),
                    CollectionObservation.observed_date <= through,
                )
                .order_by(CollectionObservation.observed_date.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if snap is None:
            continue
        facts = await _facts_as_of(session, symbol, categories, snap.observed_date)
        items.append(
            {
                "page": page,
                "symbol": symbol,
                "observed_date": snap.observed_date.isoformat(),
                "fetched_at": snap.fetched_at.isoformat(),
                "source_url": snap.source_url,
                "company_name": snap.company_name,
                "status": snap.status,
                "reason": snap.reason,
                "items": [
                    {
                        "category": row.category,
                        "account": row.account_name,
                        "account_code": row.account_code,
                        "account_group": row.account_group,
                        "qualifier": row.qualifier,
                        "period_end": row.period_end.isoformat(),
                        "period_scope": row.period_scope,
                        "period_label": row.period_label,
                        "unit": row.unit,
                        "digit": row.digit,
                        "value": _text(row.value),
                        "reason": row.value_reason,
                        "revision_seq": row.revision_seq,
                    }
                    for row in facts
                ],
            }
        )
    return items


__all__ = [
    "LOOKBACK_COLUMN",
    "PAGE_CATEGORIES",
    "REVISION_ITEMS",
    "PreviousDay",
    "SnapshotMeta",
    "ValueMeta",
    "build_consensus_view",
    "read_latest_consensus",
    "read_latest_fundamentals",
]
