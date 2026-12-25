"""The only writer of the financial data tables (hk 8730). Insert-only.

One page is one unit of work and the caller owns the transaction. The observation row
(``collection_observations``) is inserted first with ``ON CONFLICT DO NOTHING``; when
it already exists the same day's page was written and nothing else is, so a same-day
rerun writes zero rows.

Statement facts keep two kinds of rows. A *revision* (``financial_statement_values``) is
immutable and holds a value; it is inserted only when the value (or reason) differs from
the revision in force on the page's own observation date. A *confirmation*
(``financial_statement_confirmations``) says that this observation saw that revision;
it is inserted for every fact of every accepted page, the unchanged ones included,
pointing at the revision in force. Readers choose by confirmation, so a value that was
seen again later (day 1 = 100, day 3 = 100) stays the answer for day 3 even when a day 2
observation with another value is imported afterwards, and the proof that makes a
confirmation eligible (the confirming page's own commit) never depends on an older row.
Consensus estimates are one row per (metric, lookback, observation date). Broker
reports are inserted once per report.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.financial_data import (
    AnalystReport,
    CollectionObservation,
    ConsensusEstimate,
    FinancialStatementConfirmation,
    FinancialStatementValue,
)
from app.services.financial_data.facts import EstimateFact, StatementFact
from app.services.fnguide_consensus.parser import ParsedPage

SOURCE = "fnguide"
OPENDART_SOURCE = "opendart"
DATASET_STATEMENTS = "financial_statements"
DATASET_ESTIMATES = "consensus_estimates"
_CHUNK = 500

_FACT_KEY = (
    FinancialStatementValue.category,
    FinancialStatementValue.account_code,
    FinancialStatementValue.account_name,
    FinancialStatementValue.account_group,
    FinancialStatementValue.qualifier,
    FinancialStatementValue.period_end,
    FinancialStatementValue.period_scope,
)


def dataset_of(page: str) -> str:
    return DATASET_ESTIMATES if page == "Consensus" else DATASET_STATEMENTS


@dataclass(frozen=True)
class WriteOutcome:
    symbol: str
    page: str
    observed_date: str
    inserted: bool
    statement_rows: int
    statements_unchanged: int
    estimate_rows: int
    report_rows: int
    #: confirmations written: one per statement fact of the page, changed or not
    confirmation_rows: int = 0
    #: OpenDART only (hk 10448): the newest observation has the same receipt, status and
    #: row count, so the page wrote nothing at all
    unchanged: bool = False


_StatementState = tuple[Decimal | None, str | None, str | None]


class FinancialDataWriter:
    """Single writer. Construct with the caller's session; never commits by itself."""

    def __init__(self, session: AsyncSession, *, source: str = SOURCE) -> None:
        self._session = session
        self._source = source

    def _state(
        self, value: Decimal | None, reason: str | None, unit: str | None
    ) -> _StatementState:
        # OpenDART currency controls read eligibility. FnGuide retains its existing
        # value-and-reason revision rule. Decimal equality ignores printed precision.
        return value, reason, unit if self._source == "opendart" else None

    async def _history(
        self, symbol: str, categories: Sequence[str], observed_date: date
    ) -> dict[
        tuple[Any, ...],
        list[tuple[date, int, int, _StatementState, int]],
    ]:
        """Confirmed revisions: (confirming date, revision seq, value id, state, confirmation id)."""
        eligible = CollectionObservation.observed_date <= observed_date
        rows = (
            await self._session.execute(
                select(
                    *_FACT_KEY,
                    CollectionObservation.observed_date,
                    func.max(FinancialStatementValue.revision_seq).over(
                        partition_by=_FACT_KEY
                    ),
                    FinancialStatementValue.id,
                    FinancialStatementValue.value,
                    FinancialStatementValue.value_reason,
                    FinancialStatementConfirmation.id,
                    FinancialStatementValue.unit,
                )
                .select_from(FinancialStatementValue)
                .join(
                    FinancialStatementConfirmation,
                    FinancialStatementConfirmation.value_id
                    == FinancialStatementValue.id,
                )
                .join(
                    CollectionObservation,
                    CollectionObservation.id
                    == FinancialStatementConfirmation.observation_id,
                )
                .where(
                    FinancialStatementValue.source == self._source,
                    FinancialStatementValue.symbol == symbol,
                    FinancialStatementValue.category.in_(categories),
                )
                .distinct(*_FACT_KEY, eligible)
                .order_by(
                    *_FACT_KEY,
                    eligible,
                    CollectionObservation.observed_date.desc(),
                    FinancialStatementConfirmation.id.desc(),
                )
            )
        ).all()
        history: dict[tuple[Any, ...], list[Any]] = {}
        for row in rows:
            history.setdefault(tuple(row[:7]), []).append(
                (
                    row[7],
                    row[8],
                    row[9],
                    self._state(row[10], row[11], row[13]),
                    row[12],
                )
            )
        return history

    async def _write_statements(
        self,
        parsed: ParsedPage,
        *,
        observation_id: int,
        backfilled: bool,
        created_at: datetime | None,
        unproven_keys: frozenset[tuple[Any, ...]],
    ) -> tuple[int, int, int]:
        """Revisions for changed facts, one confirmation for every fact.

        Returns ``(revisions written, facts unchanged, confirmations written)``.
        """
        facts: Sequence[StatementFact] = parsed.statements
        if not facts:
            return 0, 0, 0
        history = await self._history(
            parsed.symbol,
            sorted({fact.category for fact in facts}),
            parsed.observed_date,
        )
        revision_payload: list[dict[str, Any]] = []
        revised: list[StatementFact] = []
        confirmed: dict[tuple[Any, ...], int] = {}
        for fact in facts:
            revisions = history.get(fact.key, [])
            # A fact is unchanged against what was known on its own observation date,
            # not against whatever was inserted last: a backfill may add dates that
            # precede rows a live collector already wrote. The confirmation, not the
            # revision number, is what readers order by.
            known = [r for r in revisions if r[0] <= parsed.observed_date]
            previous = max(known, key=lambda r: (r[0], r[4]), default=None)
            if previous is not None and previous[3] == self._state(
                fact.value, fact.value_reason, fact.unit
            ):
                confirmed[fact.key] = previous[2]
                continue
            revision_payload.append(
                {
                    "source": self._source,
                    "market": "kr",
                    "symbol": parsed.symbol,
                    "category": fact.category,
                    "account_code": fact.account_code,
                    "account_name": fact.account_name,
                    "account_group": fact.account_group,
                    "qualifier": fact.qualifier,
                    "period_end": fact.period_end,
                    "period_scope": fact.period_scope,
                    "period_label": fact.period_label,
                    "value": fact.value,
                    "value_reason": fact.value_reason,
                    "unit": fact.unit,
                    "digit": fact.digit,
                    "line_level": fact.line_level,
                    "parent_account_code": fact.parent_account_code,
                    "line_seq": fact.line_seq,
                    "revision_seq": max((r[1] for r in revisions), default=0) + 1,
                    "observed_date": parsed.observed_date,
                    "first_received_at": parsed.fetched_at,
                    "backfilled": backfilled,
                    **({"created_at": created_at} if created_at is not None else {}),
                }
            )
            revised.append(fact)
        # No ON CONFLICT: the symbol lock makes the next revision number safe, so a
        # collision is a bug, and a dropped fact would leave the page claimed with a
        # hole in it. The unique violation aborts the page transaction instead.
        by_key = {fact.key: fact for fact in revised}
        for start in range(0, len(revision_payload), _CHUNK):
            inserted = await self._session.execute(
                pg_insert(FinancialStatementValue)
                .values(revision_payload[start : start + _CHUNK])
                .returning(FinancialStatementValue.id, *_FACT_KEY)
            )
            for row in inserted.all():
                key = tuple(row[1:8])
                if key not in by_key:
                    raise RuntimeError("inserted revision does not match a page fact")
                confirmed[key] = row[0]
        if set(confirmed) != {fact.key for fact in facts}:
            raise RuntimeError("a page fact has no revision to confirm")
        confirmation_payload = [
            {
                "observation_id": observation_id,
                "value_id": confirmed[fact.key],
                "legacy_cell_proven": (fact.key not in unproven_keys)
                if backfilled
                else None,
                **({"created_at": created_at} if created_at is not None else {}),
            }
            for fact in facts
        ]
        for start in range(0, len(confirmation_payload), _CHUNK):
            await self._session.execute(
                pg_insert(FinancialStatementConfirmation).values(
                    confirmation_payload[start : start + _CHUNK]
                )
            )
        return (
            len(revision_payload),
            len(facts) - len(revision_payload),
            len(confirmation_payload),
        )

    async def _write_estimates(
        self,
        parsed: ParsedPage,
        *,
        backfilled: bool,
        created_at: datetime | None,
    ) -> int:
        estimates: Sequence[EstimateFact] = parsed.estimates
        payload: list[dict[str, Any]] = []
        for estimate in estimates:
            row: dict[str, Any] = {
                "source": self._source,
                "market": "kr",
                "symbol": parsed.symbol,
                "metric": estimate.metric,
                "lookback": estimate.lookback,
                "source_label": estimate.source_label,
                "value": estimate.value,
                "value_reason": estimate.value_reason,
                "unit": estimate.unit,
                "digit": estimate.digit,
                "revision_seq": 1,
                "observed_date": parsed.observed_date,
                "first_received_at": parsed.fetched_at,
                "backfilled": backfilled,
            }
            if created_at is not None:
                row["created_at"] = created_at
            payload.append(row)
        for start in range(0, len(payload), _CHUNK):
            await self._session.execute(
                pg_insert(ConsensusEstimate)
                .values(payload[start : start + _CHUNK])
                .on_conflict_do_nothing(
                    constraint="uq_consensus_estimates_observation_revision"
                )
            )
        return len(payload)

    async def _write_reports(
        self,
        parsed: ParsedPage,
        *,
        backfilled: bool,
        created_at: datetime | None,
    ) -> int:
        payload = []
        for report in parsed.reports:
            row: dict[str, Any] = {
                "source": self._source,
                "symbol": parsed.symbol,
                "report_hash": report.report_hash,
                "report_date": report.report_date,
                "broker": report.broker,
                "analyst": report.analyst,
                "title": report.title,
                "source_report_id": report.source_report_id,
                "first_received_at": parsed.fetched_at,
                "backfilled": backfilled,
            }
            if created_at is not None:
                row["created_at"] = created_at
            payload.append(row)
        for start in range(0, len(payload), _CHUNK):
            await self._session.execute(
                pg_insert(AnalystReport)
                .values(payload[start : start + _CHUNK])
                .on_conflict_do_nothing(constraint="uq_analyst_reports_natural")
            )
        return len(payload)

    async def _same_receipt_seen(self, parsed: ParsedPage) -> bool:
        """True when the newest observation of this page (on or before its date) has the
        same receipt, status and row count. Only the newest row is compared, so a return
        to an earlier receipt (A -> B -> A) is written, not skipped."""
        newest = (
            await self._session.execute(
                select(
                    CollectionObservation.source_url,
                    CollectionObservation.status,
                    CollectionObservation.row_count,
                )
                .where(
                    CollectionObservation.source == self._source,
                    CollectionObservation.dataset == dataset_of(parsed.page),
                    CollectionObservation.page == parsed.page,
                    CollectionObservation.symbol == parsed.symbol,
                    CollectionObservation.observed_date <= parsed.observed_date,
                )
                .order_by(
                    CollectionObservation.observed_date.desc(),
                    CollectionObservation.id.desc(),
                )
                .limit(1)
            )
        ).first()
        return newest is not None and tuple(newest) == (
            parsed.source_url,
            parsed.status,
            parsed.value_count,
        )

    async def write_page(
        self,
        parsed: ParsedPage,
        *,
        backfilled: bool = False,
        created_at: datetime | None = None,
        source_committed_at: datetime | None = None,
        source_snapshot_id: int | None = None,
        unproven_keys: frozenset[tuple[Any, ...]] = frozenset(),
    ) -> WriteOutcome:
        """Write one page. ``unproven_keys`` are the fact keys of a backfilled page whose
        legacy value rows did not all share the legacy snapshot's transaction."""
        # One writer per symbol at a time. Two pages of the same symbol (or a live
        # write and a backfill) would otherwise read the same revision state and
        # allocate the same next revision number.
        await self._session.execute(
            select(
                func.pg_advisory_xact_lock(
                    func.hashtextextended(f"financial_data:{parsed.symbol}", 0)
                )
            )
        )
        # hk 10448: a live OpenDART page that repeats the newest observation writes
        # nothing. Other sources and backfills always take the path below.
        if (
            self._source == OPENDART_SOURCE
            and not backfilled
            and await self._same_receipt_seen(parsed)
        ):
            return WriteOutcome(
                symbol=parsed.symbol,
                page=parsed.page,
                observed_date=parsed.observed_date.isoformat(),
                inserted=False,
                statement_rows=0,
                statements_unchanged=0,
                estimate_rows=0,
                report_rows=0,
                unchanged=True,
            )
        observation: dict[str, Any] = {
            "source": self._source,
            "dataset": dataset_of(parsed.page),
            "page": parsed.page,
            "symbol": parsed.symbol,
            "observed_date": parsed.observed_date,
            "fetched_at": parsed.fetched_at,
            "source_url": parsed.source_url,
            "company_name": parsed.company_name,
            "status": parsed.status,
            "reason": parsed.reason,
            "row_count": parsed.value_count,
            "backfilled": backfilled,
            "source_snapshot_id": source_snapshot_id,
            "source_committed_at": source_committed_at,
        }
        if created_at is not None:
            observation["created_at"] = created_at
        observation_id = (
            await self._session.execute(
                pg_insert(CollectionObservation)
                .values(observation)
                .on_conflict_do_nothing(
                    constraint="uq_collection_observations_page_day"
                )
                .returning(CollectionObservation.id)
            )
        ).scalar_one_or_none()
        if observation_id is None:
            return WriteOutcome(
                symbol=parsed.symbol,
                page=parsed.page,
                observed_date=parsed.observed_date.isoformat(),
                inserted=False,
                statement_rows=0,
                statements_unchanged=0,
                estimate_rows=0,
                report_rows=0,
            )
        statement_rows, unchanged, confirmations = await self._write_statements(
            parsed,
            observation_id=observation_id,
            backfilled=backfilled,
            created_at=created_at,
            unproven_keys=unproven_keys,
        )
        return WriteOutcome(
            symbol=parsed.symbol,
            page=parsed.page,
            observed_date=parsed.observed_date.isoformat(),
            inserted=True,
            statement_rows=statement_rows,
            statements_unchanged=unchanged,
            estimate_rows=await self._write_estimates(
                parsed, backfilled=backfilled, created_at=created_at
            ),
            report_rows=await self._write_reports(
                parsed, backfilled=backfilled, created_at=created_at
            ),
            confirmation_rows=confirmations,
        )


__all__ = [
    "DATASET_ESTIMATES",
    "DATASET_STATEMENTS",
    "SOURCE",
    "FinancialDataWriter",
    "WriteOutcome",
    "dataset_of",
]
