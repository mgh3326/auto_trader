"""Pure parsing for Naver trendProgram pages (hk 8035). No I/O, no clock, no database.

A row is either stored whole or rejected with a closed reason. Missing or malformed
numbers are never filled with zero. Each row must satisfy ``buy - sell == pure net``
for every series, otherwise it is rejected as ``net_inconsistent``.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation

from app.services.kr_program_trading.client import ProgramFetchError

AMOUNT_UNIT = "KRW"
SOURCE = "naver"

# series name -> (provider buy field, provider sell field, provider pure-net field, column stem)
SERIES: tuple[tuple[str, str, str, str, str], ...] = (
    ("arbitrage", "diffBuyAmt", "diffSellAmt", "diffPureBuyAmt", "arb"),
    ("nonarbitrage", "biDiffBuyAmt", "biDiffSellAmt", "biDiffPureBuyAmt", "nonarb"),
    ("total", "totalDiffBuyAmt", "totalDiffSellAmt", "totalDiffPureBuyAmt", "total"),
)
VALUE_COLUMNS: tuple[str, ...] = tuple(
    f"{stem}_{part}_amount"
    for _name, _buy, _sell, _net, stem in SERIES
    for part in ("buy", "sell", "net")
)
# Provider field name -> stored column (every provider field is kept exactly once).
FIELD_TO_COLUMN: dict[str, str] = {}
for _name, _buy, _sell, _net, _stem in SERIES:
    FIELD_TO_COLUMN[_buy] = f"{_stem}_buy_amount"
    FIELD_TO_COLUMN[_sell] = f"{_stem}_sell_amount"
    FIELD_TO_COLUMN[_net] = f"{_stem}_net_amount"


@dataclass(frozen=True)
class ProgramObservation:
    market: str
    venue: str
    bizdate: date
    period_type: str
    time_bucket: str
    values: Mapping[str, Decimal]
    payload_sha256: str

    @property
    def key(self) -> tuple[str, str, date, str, str]:
        return (
            self.market,
            self.venue,
            self.bizdate,
            self.period_type,
            self.time_bucket,
        )


@dataclass
class ParsedPage:
    observations: list[ProgramObservation] = field(default_factory=list)
    rejected: Counter[str] = field(default_factory=Counter)
    other_dates: int = 0
    rows_seen: int = 0
    last: bool | None = None
    oldest_bizdate: date | None = None


def _exact_decimal(value: object) -> Decimal:
    """Accept only provider strings (or plain ints) and reject floats, bools and non-finite."""
    if type(value) is int:
        return Decimal(value)
    if type(value) is not str:
        raise ValueError("not an exact decimal")
    text = value.strip().replace(",", "")
    if not text:
        raise ValueError("empty")
    try:
        result = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError("not a decimal") from exc
    if not result.is_finite():
        raise ValueError("not finite")
    return result


def _parse_bizdate(raw: object) -> date:
    if not isinstance(raw, str) or len(raw) != 8 or not raw.isdigit():
        raise ProgramFetchError("bizdate must be YYYYMMDD")
    try:
        return date(int(raw[:4]), int(raw[4:6]), int(raw[6:]))
    except ValueError as exc:
        raise ProgramFetchError("bizdate is not a calendar date") from exc


def _parse_time_bucket(raw: object) -> str | None:
    """Return HHMMSS when valid, ``None`` when absent or invalid (row is rejected)."""
    if not isinstance(raw, str) or len(raw) != 6 or not raw.isdigit():
        return None
    hour, minute, second = int(raw[:2]), int(raw[2:4]), int(raw[4:])
    if hour > 23 or minute > 59 or second > 59:
        return None
    return raw


def _last_flag(value: object) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.lower() in {"true", "false"}:
        return value.lower() == "true"
    return None


def payload_digest(
    *,
    market: str,
    venue: str,
    bizdate: date,
    period_type: str,
    time_bucket: str,
    values: Mapping[str, Decimal],
) -> str:
    """Canonical SHA-256 over the stored identity and every exact value."""
    body = {
        "market": market,
        "venue": venue,
        "bizdate": bizdate.isoformat(),
        "period_type": period_type,
        "time_bucket": time_bucket,
        "values": {column: str(values[column]) for column in sorted(values)},
    }
    encoded = json.dumps(
        body, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def parse_page(
    payload: object,
    *,
    market: str,
    venue: str,
    bizdate: date,
    period_type: str,
) -> ParsedPage:
    """Parse one trendProgram page for the requested bizdate.

    Structural faults (not an object, no content list, malformed bizdate) raise
    ``ProgramFetchError`` so the whole page is refused. Row-level problems are counted
    as rejections and the rest of the page is still usable.
    """
    if not isinstance(payload, Mapping):
        raise ProgramFetchError("trendProgram payload must be an object")
    content = payload.get("content")
    if not isinstance(content, list):
        raise ProgramFetchError("trendProgram payload must contain a content list")
    page = ParsedPage(last=_last_flag(payload.get("last")))
    target = bizdate.strftime("%Y%m%d")
    for row in content:
        if not isinstance(row, Mapping):
            raise ProgramFetchError("trendProgram content rows must be objects")
        page.rows_seen += 1
        row_date = _parse_bizdate(row.get("bizdate"))
        if page.oldest_bizdate is None or row_date < page.oldest_bizdate:
            page.oldest_bizdate = row_date
        if row_date.strftime("%Y%m%d") != target:
            page.other_dates += 1
            continue
        time_bucket = ""
        if period_type == "TIME":
            bucket = _parse_time_bucket(row.get("time"))
            if bucket is None:
                page.rejected["time_missing_or_invalid"] += 1
                continue
            time_bucket = bucket
        values: dict[str, Decimal] = {}
        reason: str | None = None
        for name, buy_field, sell_field, net_field, _stem in SERIES:
            parsed: dict[str, Decimal] = {}
            for provider_field in (buy_field, sell_field, net_field):
                if provider_field not in row:
                    reason = f"field_missing:{provider_field}"
                    break
                try:
                    parsed[provider_field] = _exact_decimal(row[provider_field])
                except ValueError:
                    reason = f"field_invalid:{provider_field}"
                    break
            if reason is not None:
                break
            if parsed[buy_field] - parsed[sell_field] != parsed[net_field]:
                reason = f"net_inconsistent:{name}"
                break
            for provider_field, number in parsed.items():
                values[FIELD_TO_COLUMN[provider_field]] = number
        if reason is not None:
            page.rejected[reason] += 1
            continue
        page.observations.append(
            ProgramObservation(
                market=market,
                venue=venue,
                bizdate=bizdate,
                period_type=period_type,
                time_bucket=time_bucket,
                values=values,
                payload_sha256=payload_digest(
                    market=market,
                    venue=venue,
                    bizdate=bizdate,
                    period_type=period_type,
                    time_bucket=time_bucket,
                    values=values,
                ),
            )
        )
    return page
