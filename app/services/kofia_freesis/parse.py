"""Pure parsing of a ``getMetaDataList.do`` response into table rows (hk 8200).

Numbers are decoded with ``Decimal`` so nothing passes through a float. A cell that is
not a usable number becomes NULL with a closed reason; the provider's own zero stays 0.
Summary rows (``합계``/``평균``) and rows before the series' documented start are not
data rows and are counted, not stored.
"""

from __future__ import annotations

import json
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from app.services.kofia_freesis.series import SOURCE, SeriesSpec

REASON_PROVIDER_NULL = "provider_null"
REASON_NOT_PROVIDED = "not_provided"
REASON_UNPARSABLE = "unparsable"
REASON_BEFORE_COVERAGE = "before_provider_coverage"
NULL_REASONS = frozenset(
    {
        REASON_PROVIDER_NULL,
        REASON_NOT_PROVIDED,
        REASON_UNPARSABLE,
        REASON_BEFORE_COVERAGE,
    }
)

SUMMARY_LABELS = frozenset({"합계", "평균"})
REJECT_BAD_DATE = "bad_date"
REJECT_SCOPE = "scope_not_market_wide"
REJECT_NOT_OBJECT = "row_not_object"
REJECT_DUPLICATE_DATE = "duplicate_date"


class ResponseShapeError(ValueError):
    """The body is not the documented ``{"ds1": [...]}`` object."""


def _reject_constant(name: str) -> Any:
    raise ResponseShapeError(f"non-finite JSON constant {name}")


def decode_body(body: bytes | str) -> dict[str, Any]:
    try:
        payload = json.loads(body, parse_float=Decimal, parse_constant=_reject_constant)
    except ResponseShapeError:
        raise
    except ValueError as exc:
        raise ResponseShapeError("body is not JSON") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("ds1"), list):
        raise ResponseShapeError("body has no ds1 list")
    return payload


def parse_number(value: Any) -> tuple[Decimal | None, str | None]:
    """Return ``(number, None)`` or ``(None, closed_reason)``."""
    if value is None:
        return None, REASON_PROVIDER_NULL
    if isinstance(value, bool):
        return None, REASON_UNPARSABLE
    if isinstance(value, int | Decimal):
        number = Decimal(value)
    elif isinstance(value, str):
        try:
            number = Decimal(value.strip())
        except InvalidOperation:
            return None, REASON_UNPARSABLE
    else:
        return None, REASON_UNPARSABLE
    if not number.is_finite():
        return None, REASON_UNPARSABLE
    return number, None


def parse_provider_date(value: Any) -> date | None:
    if not isinstance(value, str) or len(value) != 8 or not value.isdigit():
        return None
    try:
        return date(int(value[:4]), int(value[4:6]), int(value[6:]))
    except ValueError:
        return None


@dataclass
class ParsedRows:
    rows: list[dict[str, Any]] = field(default_factory=list)
    summary_rows_skipped: int = 0
    before_history_start_skipped: int = 0
    rejected: Counter[str] = field(default_factory=Counter)
    null_cells: Counter[str] = field(default_factory=Counter)

    def merge(self, other: ParsedRows) -> None:
        self.rows.extend(other.rows)
        self.summary_rows_skipped += other.summary_rows_skipped
        self.before_history_start_skipped += other.before_history_start_skipped
        self.rejected.update(other.rejected)
        self.null_cells.update(other.null_cells)


def parse_rows(
    spec: SeriesSpec, payload: dict[str, Any], *, received_at: datetime
) -> ParsedRows:
    result = ParsedRows()
    seen: set[date] = set()
    for raw in payload["ds1"]:
        if not isinstance(raw, dict):
            result.rejected[REJECT_NOT_OBJECT] += 1
            continue
        label = raw.get("TMPV1")
        if isinstance(label, str) and label in SUMMARY_LABELS:
            result.summary_rows_skipped += 1
            continue
        trade_date = parse_provider_date(label)
        if trade_date is None:
            result.rejected[REJECT_BAD_DATE] += 1
            continue
        if trade_date < spec.history_start:
            result.before_history_start_skipped += 1
            continue
        if spec.scope is not None and raw.get(spec.scope[0]) != spec.scope[1]:
            result.rejected[REJECT_SCOPE] += 1
            continue
        if trade_date in seen:
            result.rejected[REJECT_DUPLICATE_DATE] += 1
            continue
        seen.add(trade_date)
        row: dict[str, Any] = {"trade_date": trade_date}
        reasons: dict[str, str] = {}
        for column in spec.columns:
            if column.key not in raw:
                value, reason = None, REASON_NOT_PROVIDED
            else:
                value, reason = parse_number(raw[column.key])
                if (
                    column.known_from is not None
                    and trade_date < column.known_from
                    and value == 0
                ):
                    # The provider answers 0 for a column it did not yet collect.
                    value, reason = None, REASON_BEFORE_COVERAGE
            row[column.field] = value
            if reason is not None:
                reasons[column.field] = reason
                result.null_cells[reason] += 1
        row["null_reasons"] = reasons
        row["source"] = SOURCE
        row["first_received_at"] = received_at
        result.rows.append(row)
    return result
