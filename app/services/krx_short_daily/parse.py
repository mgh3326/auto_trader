"""Pure parsing for the KRX short-selling screen (hk 7302).

Numbers are exact ``Decimal`` values parsed from strings with commas stripped. A
missing, blank, dash, or unparsable field becomes NULL with a closed reason and is
never coerced to zero. A reported zero stays zero: a day with no short sales is a
fact, not a gap.

The response carries no date echo. The session date is the one the request asked
for (``trdDd``); the provider's ``CURRENT_DATETIME`` is recorded separately as the
provider's own time, and our receipt time is stored by the writer.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from app.services.krx_short_daily.errors import KrxShortMalformedError
from app.services.krx_short_daily.spec import (
    MARKETS,
    NUMERIC_FIELDS,
    SHORT_CODE,
    SOURCE,
    parse_provider_time,
)

FIELD_REASONS = frozenset({"missing", "empty", "unparsable", "negative"})
SPLIT_MISMATCH = "sum_mismatch"


@dataclass
class ParsedShort:
    rows: list[dict[str, Any]] = field(default_factory=list)
    rejected: Counter[str] = field(default_factory=Counter)
    provider_observed_at: datetime | None = None
    provider_time_raw: str | None = None
    provider_time_reason: str | None = None
    provider_rows: int = 0


def parse_decimal(raw: object) -> tuple[Decimal | None, str | None]:
    """Return ``(value, None)`` or ``(None, closed_reason)``; never zero by default."""
    if raw is None:
        return None, "missing"
    if isinstance(raw, bool) or not isinstance(raw, (str, int)):
        return None, "unparsable"
    text = str(raw).strip().replace(",", "")
    if text in ("", "-"):
        return None, "empty"
    try:
        value = Decimal(text)
    except InvalidOperation:
        return None, "unparsable"
    if not value.is_finite():
        return None, "unparsable"
    if value < 0:
        return None, "negative"
    return value, None


def _string(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    return text or None


def _split_reasons(values: dict[str, Decimal | None], suffix: str) -> dict[str, str]:
    """Flag (not drop) a row whose uptick split does not add up to the total."""
    total = values[f"cvsrtsell_trd{suffix}"]
    applied = values[f"uptick_appl_trd{suffix}"]
    exempt = values[f"uptick_excpt_trd{suffix}"]
    if total is None or applied is None or exempt is None:
        return {}
    if applied + exempt != total:
        return {f"_uptick_split_{suffix}": SPLIT_MISMATCH}
    return {}


def parse_short_payload(
    payload: object, *, market: str, session_date: date
) -> ParsedShort:
    """Parse one market's OutBlock_1 rows for the requested session date."""
    if market not in MARKETS:
        raise ValueError("market must be kospi or kosdaq")
    if not isinstance(payload, Mapping):
        raise KrxShortMalformedError("payload_not_object")
    block = payload.get("OutBlock_1")
    if not isinstance(block, list) or any(not isinstance(r, Mapping) for r in block):
        raise KrxShortMalformedError("outblock_missing")

    observed_at, time_reason = parse_provider_time(payload.get("CURRENT_DATETIME"))
    time_raw = _string(payload.get("CURRENT_DATETIME"))
    result = ParsedShort(
        provider_observed_at=observed_at,
        provider_time_raw=time_raw,
        provider_time_reason=time_reason,
        provider_rows=len(block),
    )
    seen: set[str] = set()
    for raw_row in block:
        symbol = _string(raw_row.get("ISU_CD"))
        if symbol is None or not SHORT_CODE.fullmatch(symbol):
            result.rejected["symbol_not_short_code"] += 1
            continue
        if symbol in seen:
            result.rejected["duplicate_symbol"] += 1
            continue
        seen.add(symbol)

        values: dict[str, Decimal | None] = {}
        reasons: dict[str, str] = {}
        for source_key, column in NUMERIC_FIELDS.items():
            value, reason = parse_decimal(raw_row.get(source_key))
            values[column] = value
            if reason is not None:
                reasons[column] = reason
        reasons.update(_split_reasons(values, "vol"))
        reasons.update(_split_reasons(values, "val"))
        if time_reason is not None:
            reasons["provider_observed_at"] = time_reason
        result.rows.append(
            {
                "symbol": symbol,
                "session_date": session_date,
                "market": market,
                "name": _string(raw_row.get("ISU_ABBRV")),
                "secugrp_nm": _string(raw_row.get("SECUGRP_NM")),
                **values,
                "field_reasons": reasons,
                "provider_observed_at": observed_at,
                "provider_time_raw": time_raw,
                "source": SOURCE,
            }
        )
    return result
