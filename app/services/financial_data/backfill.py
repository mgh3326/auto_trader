"""Move the legacy ``fnguide_*`` snapshots into the data-type tables (hk 8730).

Each legacy snapshot becomes one page write with its original times (``fetched_at`` is
``first_received_at``, the snapshot's ``created_at`` the row's ``created_at``) and
``backfilled = true``, so a reader asking about an earlier cutoff sees the same rows it
saw before. Snapshots are replayed oldest first per symbol, which is what makes the
revision rule (insert only when the value changed) reproduce the history.

Commit evidence. The committed screener read needs the legacy snapshot's own commit
time and, per value, that the value was written in the snapshot's transaction. Both are
proven here, once, from the legacy rows (``xmin`` and ``pg_xact_commit_timestamp``): the
snapshot's commit time goes on the observation (``source_committed_at``; NULL when the
timestamp is not retained or not tracked, and then no fact of that page is visible to the
committed read), and every confirmed fact records ``legacy_cell_proven`` - true only when
every legacy value row behind it shares the snapshot's transaction. One foreign value row
therefore costs only its own fact, not the page's other facts or the page's freshness.

The observation also records the legacy snapshot it came from (``source_snapshot_id``).
A dry run is the verification before promotion; it is clean only when all of these are 0:

* ``missing_in_target`` - legacy snapshots with no observation row yet;
* ``conflicting_in_target`` - an observation row exists for the page-day but was not
  imported from this snapshot (a live claim, or an import of another snapshot);
* ``missing_confirmations`` - mapped statement facts of an imported page that have no
  confirmation row, and ``missing_estimates`` for consensus estimate rows.

``commit_unproven`` (snapshot commit time unavailable) and ``cells_unproven`` (facts with a
legacy value row from another transaction) are counted, not failures: those facts are
simply not eligible for the committed read, exactly as before.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import case, func, literal_column, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.financial_data import (
    CollectionObservation,
    ConsensusEstimate,
    FinancialStatementConfirmation,
)
from app.models.fnguide import FnguideReport, FnguideSnapshot, FnguideValue
from app.services.financial_data.facts import StatementFact, cells_to_facts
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
    conflicting_in_target: int = 0
    missing_confirmations: int = 0
    missing_estimates: int = 0
    commit_unproven: int = 0
    cells_unproven: int = 0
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

    @property
    def verified(self) -> bool:
        """The target holds every legacy snapshot, as itself, with its facts."""
        return not (
            self.missing_in_target
            or self.conflicting_in_target
            or self.missing_confirmations
            or self.missing_estimates
        )

    def as_dict(self) -> dict[str, Any]:
        data = dict(self.__dict__)
        data["unmapped_sections"] = dict(sorted(self.unmapped_sections.items()))
        data["verified"] = self.verified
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


async def _commit_evidence(
    session: AsyncSession, snapshot_id: int
) -> tuple[Any, frozenset[int]]:
    """``(snapshot commit time, ids of legacy values from another transaction)``.

    The commit time is NULL when commit timestamps are not tracked or the timestamp is no
    longer retained; the lookup is guarded because PostgreSQL raises for an ordinary
    transaction id when tracking is off. The foreign ids are every value row whose
    ``xmin`` differs from the snapshot's.
    """
    committed_at = (
        await session.execute(
            select(
                case(
                    (
                        func.current_setting("track_commit_timestamp") == "on",
                        func.pg_xact_commit_timestamp(literal_column("s.xmin")),
                    ),
                    else_=None,
                )
            )
            .select_from(FnguideSnapshot.__table__.alias("s"))
            .where(literal_column("s.id") == snapshot_id)
        )
    ).scalar_one_or_none()
    foreign = (
        await session.execute(
            select(literal_column("v.id"))
            .select_from(
                FnguideValue.__table__.alias("v").join(
                    FnguideSnapshot.__table__.alias("s"),
                    literal_column("v.snapshot_id") == literal_column("s.id"),
                )
            )
            .where(
                literal_column("s.id") == snapshot_id,
                literal_column("v.xmin::text") != literal_column("s.xmin::text"),
            )
        )
    ).scalars()
    return committed_at, frozenset(foreign)


def _unproven_fact_keys(
    values: Sequence[FnguideValue], foreign_ids: frozenset[int]
) -> frozenset[tuple[Any, ...]]:
    """Keys of the facts whose contributing legacy value row is from another transaction.

    ``cells_to_facts`` keeps the first cell of a duplicated fact key, so that cell is the
    one that contributes; a later duplicate does not decide the fact's proof.
    """
    if not foreign_ids:
        return frozenset()
    contributing: dict[tuple[Any, ...], int] = {}
    for value in values:
        for fact in _facts_of(value):
            contributing.setdefault(fact.key, value.id)
    return frozenset(key for key, vid in contributing.items() if vid in foreign_ids)


def _facts_of(value: FnguideValue) -> Sequence[StatementFact]:
    return cells_to_facts(
        [
            ValueRow(
                section=value.section,
                item_name=value.item_name,
                item_code=value.item_code,
                item_qualifier=value.item_qualifier,
                column_key=value.column_key,
                column_label=value.column_label,
                value_text=value.value_text,
                value_reason=value.value_reason,
                unit=value.unit,
                digit=value.digit,
            )
        ]
    ).statements


async def _observation_state(
    session: AsyncSession, snapshot: FnguideSnapshot
) -> tuple[int | None, int | None]:
    """``(observation id, its source snapshot id)`` of the snapshot's page-day, if any."""
    row = (
        await session.execute(
            select(
                CollectionObservation.id, CollectionObservation.source_snapshot_id
            ).where(
                CollectionObservation.source == SOURCE,
                CollectionObservation.dataset == dataset_of(snapshot.page),
                CollectionObservation.page == snapshot.page,
                CollectionObservation.symbol == snapshot.symbol,
                CollectionObservation.observed_date == snapshot.observed_date,
            )
        )
    ).first()
    return (None, None) if row is None else (row[0], row[1])


async def _missing_for_observation(
    session: AsyncSession, observation_id: int, parsed: ParsedPage
) -> tuple[int, int]:
    """``(statement facts without a confirmation, estimates short of the expected)``."""
    confirmations = (
        await session.execute(
            select(func.count())
            .select_from(FinancialStatementConfirmation)
            .where(FinancialStatementConfirmation.observation_id == observation_id)
        )
    ).scalar_one()
    estimates = (
        await session.execute(
            select(func.count())
            .select_from(ConsensusEstimate)
            .where(
                ConsensusEstimate.source == SOURCE,
                ConsensusEstimate.symbol == parsed.symbol,
                ConsensusEstimate.observed_date == parsed.observed_date,
            )
        )
    ).scalar_one()
    expected_estimates = len(parsed.estimates) if parsed.page == "Consensus" else 0
    return (
        max(len(parsed.statements) - confirmations, 0),
        max(expected_estimates - estimates, 0),
    )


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
            observation_id, imported_from = await _observation_state(session, snapshot)
            if observation_id is None:
                report.missing_in_target += 1
            elif imported_from != snapshot.id:
                report.conflicting_in_target += 1
            else:
                missing_statements, missing_estimates = await _missing_for_observation(
                    session, observation_id, parsed
                )
                report.missing_confirmations += missing_statements
                report.missing_estimates += missing_estimates
            if not commit:
                continue
            if observation_id is not None and imported_from != snapshot.id:
                # A live claim of the same page-day: never overwritten or counted as the
                # replay. The report says so and the promotion gate holds.
                continue
            committed_at, foreign_ids = await _commit_evidence(session, snapshot.id)
            unproven = _unproven_fact_keys(values, foreign_ids)
            if committed_at is None:
                report.commit_unproven += 1
            report.cells_unproven += len(unproven)
            outcome = await writer.write_page(
                parsed,
                backfilled=True,
                created_at=snapshot.created_at,
                source_committed_at=committed_at,
                source_snapshot_id=snapshot.id,
                unproven_keys=unproven,
            )
            if not outcome.inserted:
                report.already_present += 1
            report.statement_rows_written += outcome.statement_rows
            report.statements_unchanged += outcome.statements_unchanged
            report.estimate_rows_written += outcome.estimate_rows
            report.report_rows_written += outcome.report_rows


__all__ = ["BackfillReport", "backfill_symbols"]
