"""Move the legacy ``fnguide_*`` snapshots into the data-type tables (hk 8730).

Each legacy snapshot becomes one page write with its original times (``fetched_at`` is
``first_received_at``, the snapshot's ``created_at`` the row's ``created_at``) and
``backfilled = true``, so a reader asking about an earlier cutoff sees the same rows it
saw before. Snapshots are replayed oldest first per symbol, which is what makes the
revision rule (insert only when the value changed) reproduce the history.

Commit evidence. The committed screener read needs the legacy snapshot's own commit
time and that its values were written in the same transaction. Both are proven here,
once, from the legacy rows (``xmin`` and ``pg_xact_commit_timestamp``) and stored as
``source_committed_at``; a snapshot whose values share its transaction and whose commit
time is retained gets it, any other gets NULL and stays invisible to the committed read.

``missing_in_target`` counts legacy snapshots that have no observation row yet. A
dry run that reports 0 after the last backfill is the check that the copy is complete.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import case, func, literal_column, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.financial_data import CollectionObservation
from app.models.fnguide import FnguideReport, FnguideSnapshot, FnguideValue
from app.services.financial_data.facts import cells_to_facts
from app.services.financial_data.writer import SOURCE, FinancialDataWriter, dataset_of
from app.services.fnguide_consensus.parser import (
    NO_MAPPED_VALUES,
    ParsedPage,
    ReportRow,
    ValueRow,
)


@dataclass
class BackfillReport:
    symbols: int = 0
    snapshots: int = 0
    already_present: int = 0
    missing_in_target: int = 0
    commit_unproven: int = 0
    cells: int = 0
    statement_facts: int = 0
    estimate_facts: int = 0
    statement_rows_written: int = 0
    statements_unchanged: int = 0
    estimate_rows_written: int = 0
    report_rows_written: int = 0
    unmapped_sections: Counter[str] = field(default_factory=Counter)
    unplaced_skipped: int = 0
    derived_skipped: int = 0

    def as_dict(self) -> dict[str, Any]:
        data = dict(self.__dict__)
        data["unmapped_sections"] = dict(sorted(self.unmapped_sections.items()))
        return data


def _to_parsed(
    snapshot: FnguideSnapshot,
    values: Sequence[FnguideValue],
    reports: Sequence[FnguideReport],
) -> ParsedPage:
    cells = [
        ValueRow(
            section=v.section,
            item_name=v.item_name,
            item_code=v.item_code,
            item_qualifier=v.item_qualifier,
            column_key=v.column_key,
            column_label=v.column_label,
            value_text=v.value_text,
            value_reason=v.value_reason,
            unit=v.unit,
            digit=v.digit,
        )
        for v in values
    ]
    facts = cells_to_facts(cells)
    parsed = bool(facts.statements or facts.estimates)
    status, reason = snapshot.status, snapshot.reason
    if status == "parsed" and not parsed:
        status, reason = "no_values", NO_MAPPED_VALUES
    elif status == "no_values" and parsed:
        status, reason = "parsed", None
    return ParsedPage(
        symbol=snapshot.symbol,
        page=snapshot.page,
        observed_date=snapshot.observed_date,
        fetched_at=snapshot.fetched_at,
        source_url=snapshot.source_url,
        page_title=snapshot.page_title,
        company_name=snapshot.company_name,
        status=status,
        reason=reason,
        values=cells,
        reports=[
            ReportRow(
                report_hash=r.report_hash,
                report_date=r.report_date,
                broker=r.broker,
                analyst=r.analyst,
                title=r.title,
                source_report_id=r.source_report_id,
            )
            for r in reports
        ],
        statements=facts.statements,
        estimates=facts.estimates,
        derived_skipped=facts.derived_skipped,
        unplaced_skipped=facts.unplaced_skipped,
        unmapped_sections=facts.unmapped_sections,
    )


async def _commit_evidence(session: AsyncSession, snapshot_id: int) -> Any:
    """The legacy snapshot's commit time if every value shares its transaction."""
    row = (
        await session.execute(
            select(
                # The function raises for an ordinary transaction when commit
                # timestamps are not tracked; then the evidence is simply absent.
                case(
                    (
                        func.current_setting("track_commit_timestamp") == "on",
                        func.pg_xact_commit_timestamp(literal_column("s.xmin")),
                    ),
                    else_=None,
                ),
                select(func.count())
                .select_from(FnguideValue.__table__.alias("v"))
                .where(
                    literal_column("v.snapshot_id") == literal_column("s.id"),
                    literal_column("v.xmin::text") != literal_column("s.xmin::text"),
                )
                .scalar_subquery(),
            )
            .select_from(FnguideSnapshot.__table__.alias("s"))
            .where(literal_column("s.id") == snapshot_id)
        )
    ).one()
    committed_at, foreign_values = row
    return committed_at if foreign_values == 0 else None


async def backfill_symbols(
    session: AsyncSession,
    symbols: Iterable[str],
    *,
    commit: bool,
    report: BackfillReport,
) -> None:
    """Replay the legacy snapshots of ``symbols``. ``commit=False`` only counts."""
    writer = FinancialDataWriter(session)
    for symbol in symbols:
        report.symbols += 1
        snapshots = (
            await session.scalars(
                select(FnguideSnapshot)
                .where(FnguideSnapshot.symbol == symbol)
                .order_by(FnguideSnapshot.observed_date, FnguideSnapshot.id)
            )
        ).all()
        for snapshot in snapshots:
            values = (
                await session.scalars(
                    select(FnguideValue)
                    .where(FnguideValue.snapshot_id == snapshot.id)
                    .order_by(FnguideValue.id)
                )
            ).all()
            reports = (
                await session.scalars(
                    select(FnguideReport).where(
                        FnguideReport.snapshot_id == snapshot.id
                    )
                )
            ).all()
            parsed = _to_parsed(snapshot, values, reports)
            report.snapshots += 1
            report.cells += len(values)
            report.statement_facts += len(parsed.statements)
            report.estimate_facts += len(parsed.estimates)
            report.unplaced_skipped += parsed.unplaced_skipped
            report.derived_skipped += parsed.derived_skipped
            report.unmapped_sections.update(parsed.unmapped_sections)
            present = (
                await session.execute(
                    select(CollectionObservation.id).where(
                        CollectionObservation.source == SOURCE,
                        CollectionObservation.dataset == dataset_of(snapshot.page),
                        CollectionObservation.page == snapshot.page,
                        CollectionObservation.symbol == snapshot.symbol,
                        CollectionObservation.observed_date == snapshot.observed_date,
                    )
                )
            ).first()
            if present is None:
                report.missing_in_target += 1
            if not commit:
                continue
            committed_at = await _commit_evidence(session, snapshot.id)
            if committed_at is None:
                report.commit_unproven += 1
            outcome = await writer.write_page(
                parsed,
                backfilled=True,
                created_at=snapshot.created_at,
                source_committed_at=committed_at,
            )
            if not outcome.inserted:
                report.already_present += 1
            report.statement_rows_written += outcome.statement_rows
            report.statements_unchanged += outcome.statements_unchanged
            report.estimate_rows_written += outcome.estimate_rows
            report.report_rows_written += outcome.report_rows


__all__ = ["BackfillReport", "backfill_symbols"]
