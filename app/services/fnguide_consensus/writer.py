"""The only writer of ``fnguide_*`` tables (hk 6508). Insert-only.

A snapshot is keyed by (symbol, page, observed_date). The snapshot insert uses
``ON CONFLICT DO NOTHING ... RETURNING id``; when it returns nothing the same
day's snapshot already exists and no child row is inserted, so a same-day rerun
writes zero rows. Each page is one unit of work: the caller owns the transaction
and commits per page.

hk 8654: a page in ``SKIP_UNCHANGED_PAGES`` (Finance) is not stored again when its
status, reason and kept cells equal the latest stored snapshot of the same symbol
and page; readers take the latest ``observed_date <= D`` snapshot, which then is the
first observation of the run. ``raw_embedded`` is never stored (nothing reads it).
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.fnguide import FnguideReport, FnguideSnapshot, FnguideValue
from app.services.fnguide_consensus.kept_items import (
    RAW_NOT_STORED,
    SKIP_UNCHANGED_PAGES,
)
from app.services.fnguide_consensus.parser import ParsedPage, ValueRow

_CHUNK = 500


@dataclass(frozen=True)
class WriteOutcome:
    symbol: str
    page: str
    observed_date: str
    inserted: bool
    value_rows: int
    report_rows: int
    #: True when the page equals the latest stored snapshot and was not stored.
    skipped_unchanged: bool = False


_CELL = tuple[
    str, str, str, str, str, str | None, str | None, str | None, str | None, int | None
]


def _cell(
    section: str,
    item_name: str,
    item_code: str,
    item_qualifier: str,
    column_key: str,
    column_label: str | None,
    value_text: str | None,
    value_reason: str | None,
    unit: str | None,
    digit: int | None,
) -> _CELL:
    return (
        section,
        item_name,
        item_code,
        item_qualifier,
        column_key,
        column_label,
        value_text,
        value_reason,
        unit,
        digit,
    )


def _parsed_cells(values: list[ValueRow]) -> set[_CELL]:
    return {
        _cell(
            v.section,
            v.item_name,
            v.item_code,
            v.item_qualifier,
            v.column_key,
            v.column_label,
            v.value_text,
            v.value_reason,
            v.unit,
            v.digit,
        )
        for v in values
    }


def snapshot_values(parsed: ParsedPage) -> dict[str, object]:
    return {
        "symbol": parsed.symbol,
        "page": parsed.page,
        "observed_date": parsed.observed_date,
        "fetched_at": parsed.fetched_at,
        "source_url": parsed.source_url,
        "page_title": parsed.page_title,
        "company_name": parsed.company_name,
        "status": parsed.status,
        "reason": parsed.reason,
        "headers": parsed.headers,
        # hk 8654: the embedded JSON is not stored; nothing reads it.
        "raw_embedded": None,
        "raw_reason": RAW_NOT_STORED,
        "value_count": parsed.value_count,
        "report_count": parsed.report_count,
        "skipped_items": parsed.skipped_items,
        "unparsed_blocks": parsed.unparsed_blocks,
        "duplicate_keys": parsed.duplicate_keys,
    }


class FnguideSnapshotWriter:
    """Single writer. Construct with the caller's session; never commits by itself."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def _equals_latest(self, parsed: ParsedPage) -> bool:
        """True when the latest stored snapshot of this symbol/page equals ``parsed``."""
        latest = (
            await self._session.execute(
                select(
                    FnguideSnapshot.id, FnguideSnapshot.status, FnguideSnapshot.reason
                )
                .where(
                    FnguideSnapshot.symbol == parsed.symbol,
                    FnguideSnapshot.page == parsed.page,
                    FnguideSnapshot.observed_date <= parsed.observed_date,
                )
                .order_by(
                    FnguideSnapshot.observed_date.desc(), FnguideSnapshot.id.desc()
                )
                .limit(1)
            )
        ).first()
        if latest is None:
            return False
        snapshot_id, status, reason = latest
        if status != parsed.status or reason != parsed.reason:
            return False
        rows = (
            await self._session.execute(
                select(
                    FnguideValue.section,
                    FnguideValue.item_name,
                    FnguideValue.item_code,
                    FnguideValue.item_qualifier,
                    FnguideValue.column_key,
                    FnguideValue.column_label,
                    FnguideValue.value_text,
                    FnguideValue.value_reason,
                    FnguideValue.unit,
                    FnguideValue.digit,
                ).where(FnguideValue.snapshot_id == snapshot_id)
            )
        ).all()
        return {_cell(*row) for row in rows} == _parsed_cells(parsed.values)

    async def write_page(self, parsed: ParsedPage) -> WriteOutcome:
        if parsed.page in SKIP_UNCHANGED_PAGES and await self._equals_latest(parsed):
            return WriteOutcome(
                symbol=parsed.symbol,
                page=parsed.page,
                observed_date=parsed.observed_date.isoformat(),
                inserted=False,
                value_rows=0,
                report_rows=0,
                skipped_unchanged=True,
            )
        stmt = (
            pg_insert(FnguideSnapshot)
            .values(**snapshot_values(parsed))
            .on_conflict_do_nothing(constraint="uq_fnguide_snapshots_symbol_page_date")
            .returning(FnguideSnapshot.id)
        )
        snapshot_id = (await self._session.execute(stmt)).scalar_one_or_none()
        outcome = WriteOutcome(
            symbol=parsed.symbol,
            page=parsed.page,
            observed_date=parsed.observed_date.isoformat(),
            inserted=snapshot_id is not None,
            value_rows=0,
            report_rows=0,
        )
        if snapshot_id is None:
            return outcome

        value_payload = [
            {
                "snapshot_id": snapshot_id,
                "section": row.section,
                "item_name": row.item_name,
                "item_code": row.item_code,
                "item_qualifier": row.item_qualifier,
                "column_key": row.column_key,
                "column_label": row.column_label,
                "value_text": row.value_text,
                "value_reason": row.value_reason,
                "unit": row.unit,
                "digit": row.digit,
            }
            for row in parsed.values
        ]
        for start in range(0, len(value_payload), _CHUNK):
            chunk = value_payload[start : start + _CHUNK]
            await self._session.execute(
                pg_insert(FnguideValue)
                .values(chunk)
                .on_conflict_do_nothing(constraint="uq_fnguide_values_natural")
            )

        report_payload = [
            {
                "snapshot_id": snapshot_id,
                "symbol": parsed.symbol,
                "observed_date": parsed.observed_date,
                "report_hash": row.report_hash,
                "report_date": row.report_date,
                "broker": row.broker,
                "analyst": row.analyst,
                "title": row.title,
                "source_report_id": row.source_report_id,
            }
            for row in parsed.reports
        ]
        for start in range(0, len(report_payload), _CHUNK):
            chunk = report_payload[start : start + _CHUNK]
            await self._session.execute(
                pg_insert(FnguideReport)
                .values(chunk)
                .on_conflict_do_nothing(constraint="uq_fnguide_reports_natural")
            )

        return WriteOutcome(
            symbol=parsed.symbol,
            page=parsed.page,
            observed_date=parsed.observed_date.isoformat(),
            inserted=True,
            value_rows=len(value_payload),
            report_rows=len(report_payload),
        )


__all__ = ["FnguideSnapshotWriter", "WriteOutcome", "snapshot_values"]
