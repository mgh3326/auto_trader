"""hk 7348 — read-only difference report: stored KR trading flags vs a Toss snapshot.

Pure module: no DB, no network, no clock. The caller supplies the Toss snapshot
file, the stored 6503 records (``{symbol: {category: FlagRecord}}``), the current
#925 after-market list rows and the clock.

Two comparisons:

* Per symbol, the stored ``trading_halt`` and ``delisting_trade`` states against
  the snapshot's halt value (``tradingSuspended`` OR ``krxTradingSuspended``) and
  its ``clearance`` value. A missing or stale stored row is its own class and is
  never read as ``none``.
* The #925 after-market list against a rule-level candidate file. Each candidate
  the list omits gets one primary reason, chosen by a fixed precedence.

The Toss snapshot is an unofficial web export. ``nxtSupported``,
``nxtTradingSuspended`` and ``riskLevel`` are not read here.
"""

from __future__ import annotations

import csv
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from app.services.kr_trading_flags import vocabulary as v
from app.services.kr_trading_flags.gate import FLAG_MAX_AGE, apply_trading_flag_gate
from app.services.kr_trading_flags.store import FlagRecord

REQUIRED_COLUMNS: tuple[str, ...] = (
    "code",
    "tradingSuspended",
    "krxTradingSuspended",
    "clearance",
    "commonShare",
    "spac",
)
_CODE_RE = re.compile(r"[0-9A-Z]{6}")
_BOOLEAN_TEXT = {"True": True, "False": False}

HALT_CATEGORY = v.CATEGORY_TRADING_HALT
DELISTING_CATEGORY = v.CATEGORY_DELISTING_TRADE
COMPARED_CATEGORIES: tuple[str, ...] = (HALT_CATEGORY, DELISTING_CATEGORY)
_POSITIVE_STATE: dict[str, str] = {
    HALT_CATEGORY: "halted",
    DELISTING_CATEGORY: "in_progress",
}
_NEGATIVE_STATE = "none"

AGREE_FLAGGED = "agree_flagged"
AGREE_CLEAR = "agree_clear"
DISAGREE_STORED_FLAGGED = "disagree_stored_flagged_snapshot_clear"
DISAGREE_STORED_CLEAR = "disagree_stored_clear_snapshot_flagged"
STORED_UNMAPPED = "stored_unmapped"
UNKNOWN_NO_ROW = "unknown_no_stored_row"
UNKNOWN_STALE = "unknown_stale_stored_row"

AGREEMENT_CLASSES: tuple[str, ...] = (
    AGREE_FLAGGED,
    AGREE_CLEAR,
    DISAGREE_STORED_FLAGGED,
    DISAGREE_STORED_CLEAR,
    STORED_UNMAPPED,
    UNKNOWN_NO_ROW,
    UNKNOWN_STALE,
)
DISAGREEMENT_CLASSES = frozenset({DISAGREE_STORED_FLAGGED, DISAGREE_STORED_CLEAR})

REASON_MANAGEMENT = "management"
REASON_ALERT = "alert"
REASON_HALT = "halt"
REASON_DELISTING = "delisting_trade"
REASON_SPAC = "spac"
REASON_NOT_COMMON = "not_common"
REASON_UNEXPLAINED = "unexplained"

#: Precedence for a candidate's primary reason. The first match wins.
LIST_REASON_ORDER: tuple[str, ...] = (
    REASON_MANAGEMENT,
    REASON_ALERT,
    REASON_HALT,
    REASON_DELISTING,
    REASON_SPAC,
    REASON_NOT_COMMON,
    REASON_UNEXPLAINED,
)

#: Screener gate reason codes (``gate.EXCLUSION_REASON_CODE``) -> list reason.
_GATE_REASON_TO_LIST_REASON: dict[str, str] = {
    "management_designated": REASON_MANAGEMENT,
    "market_alert_warning": REASON_ALERT,
    "market_alert_risk": REASON_ALERT,
    "trading_halt": REASON_HALT,
    "delisting_trade_in_progress": REASON_DELISTING,
}


class SnapshotFormatError(ValueError):
    """The snapshot cannot be read exactly. Nothing is compared."""


@dataclass(frozen=True)
class SnapshotRow:
    symbol: str
    trading_suspended: bool
    krx_trading_suspended: bool
    clearance: bool
    common_share: bool
    spac: bool

    @property
    def halted(self) -> bool:
        return self.trading_suspended or self.krx_trading_suspended


@dataclass(frozen=True)
class SnapshotLoad:
    rows: Mapping[str, SnapshotRow]
    invalid_code_rows: int


def _flag(raw: Mapping[str, str | None], column: str, line_no: int) -> bool:
    value = (raw.get(column) or "").strip()
    if value not in _BOOLEAN_TEXT:
        raise SnapshotFormatError(f"line {line_no}: {column} is not True/False")
    return _BOOLEAN_TEXT[value]


def kr_symbol_from_toss_code(raw: str) -> str | None:
    """Toss exports a KR code as ``A`` + the six-character KRX short code (A000390).

    The same rule as ``kr_symbol_universe_service.normalize_krx_after_list_symbols``,
    which additionally zero-pads short numeric codes. The Toss export never sends
    those, so this rule rejects them instead. The parity test pins the shared cases.
    Returns ``None`` for anything that is not then six KR characters.
    """
    text = raw.strip().upper()
    if len(text) == 7 and text.startswith("A"):
        text = text[1:]
    return text if _CODE_RE.fullmatch(text) else None


def parse_snapshot(path: Path) -> SnapshotLoad:
    """Read a Toss flags snapshot CSV. Rows whose code is not a KR short code
    (after ``kr_symbol_from_toss_code``) are counted and skipped. Any other defect
    fails the whole read."""
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        header = reader.fieldnames or []
        missing = [column for column in REQUIRED_COLUMNS if column not in header]
        if missing:
            raise SnapshotFormatError(f"missing columns: {', '.join(missing)}")
        rows: dict[str, SnapshotRow] = {}
        invalid = 0
        for line_no, raw in enumerate(reader, start=2):
            code = kr_symbol_from_toss_code(raw.get("code") or "")
            if code is None:
                invalid += 1
                continue
            if code in rows:
                raise SnapshotFormatError(f"line {line_no}: duplicate code")
            rows[code] = SnapshotRow(
                symbol=code,
                trading_suspended=_flag(raw, "tradingSuspended", line_no),
                krx_trading_suspended=_flag(raw, "krxTradingSuspended", line_no),
                clearance=_flag(raw, "clearance", line_no),
                common_share=_flag(raw, "commonShare", line_no),
                spac=_flag(raw, "spac", line_no),
            )
    return SnapshotLoad(rows=rows, invalid_code_rows=invalid)


def _usable_record(
    records: Mapping[str, Mapping[str, FlagRecord]],
    symbol: str,
    category: str,
    *,
    now: datetime,
    max_age: timedelta,
) -> tuple[FlagRecord | None, bool]:
    """Return ``(record, stale)``. A stale record is reported and treated as absent."""
    record = records.get(symbol, {}).get(category)
    if record is None:
        return None, False
    if now - record.observed_at > max_age:
        return None, True
    return record, False


def agreement_class(
    category: str,
    record: FlagRecord | None,
    *,
    stale: bool,
    snapshot_flagged: bool,
) -> str:
    if record is None:
        return UNKNOWN_STALE if stale else UNKNOWN_NO_ROW
    if record.state == v.STATE_UNMAPPED:
        return STORED_UNMAPPED
    positive = _POSITIVE_STATE[category]
    if record.state not in (positive, _NEGATIVE_STATE):
        raise ValueError(f"stored {category} state outside its closed vocabulary")
    stored_flagged = record.state == positive
    if stored_flagged == snapshot_flagged:
        return AGREE_FLAGGED if snapshot_flagged else AGREE_CLEAR
    return DISAGREE_STORED_FLAGGED if stored_flagged else DISAGREE_STORED_CLEAR


def compare_snapshot(
    rows: Mapping[str, SnapshotRow],
    records: Mapping[str, Mapping[str, FlagRecord]],
    *,
    now: datetime,
    max_age: timedelta = FLAG_MAX_AGE,
) -> dict[str, Any]:
    counts: dict[str, dict[str, int]] = {
        category: dict.fromkeys(AGREEMENT_CLASSES, 0)
        for category in COMPARED_CATEGORIES
    }
    disagreements: dict[str, list[dict[str, Any]]] = {
        category: [] for category in COMPARED_CATEGORIES
    }
    stale_pairs = 0
    for symbol, row in rows.items():
        pairs = (
            (HALT_CATEGORY, row.halted),
            (DELISTING_CATEGORY, row.clearance),
        )
        for category, snapshot_flagged in pairs:
            record, stale = _usable_record(
                records, symbol, category, now=now, max_age=max_age
            )
            stale_pairs += int(stale)
            cls = agreement_class(
                category, record, stale=stale, snapshot_flagged=snapshot_flagged
            )
            counts[category][cls] += 1
            if cls in DISAGREEMENT_CLASSES and record is not None:
                disagreements[category].append(
                    {
                        "symbol": symbol,
                        "class": cls,
                        "stored_state": record.state,
                        "stored_observed_at": record.observed_at.isoformat(),
                        "snapshot_flagged": snapshot_flagged,
                    }
                )
    return {
        "stale_stored_pairs": stale_pairs,
        "categories": {
            category: {
                "counts": counts[category],
                "disagreements_total": len(disagreements[category]),
                "disagreements": disagreements[category],
            }
            for category in COMPARED_CATEGORIES
        },
    }


def _primary_reason(
    symbol: str,
    row: SnapshotRow,
    records: Mapping[str, Mapping[str, FlagRecord]],
    *,
    now: datetime,
    max_age: timedelta,
) -> tuple[str, list[str], int]:
    """Return ``(primary, all_reasons_in_order, stale_records_seen)``.

    The screener gate supplies the 6503 reasons, so this report applies the same
    exclusion and staleness rules the screener applies.
    """
    outcome = apply_trading_flag_gate(
        [{"symbol": symbol}],
        symbol_of=lambda item: item["symbol"],
        records=records,
        now=now,
        max_age=max_age,
    )
    found: set[str] = set()
    for entry in outcome.excluded:
        for reason in entry["reasons"]:
            found.add(_GATE_REASON_TO_LIST_REASON[reason["reason"]])
    if row.spac:
        found.add(REASON_SPAC)
    if not row.common_share:
        found.add(REASON_NOT_COMMON)
    ordered = [reason for reason in LIST_REASON_ORDER if reason in found]
    primary = ordered[0] if ordered else REASON_UNEXPLAINED
    return primary, ordered, len(outcome.stale)


def compare_list(
    listed_symbols: Iterable[str],
    candidates: Mapping[str, SnapshotRow],
    records: Mapping[str, Mapping[str, FlagRecord]],
    *,
    now: datetime,
    max_age: timedelta = FLAG_MAX_AGE,
) -> dict[str, Any]:
    listed = frozenset(listed_symbols)
    candidate_codes = frozenset(candidates)
    by_reason: dict[str, int] = dict.fromkeys(LIST_REASON_ORDER, 0)
    not_listed: list[dict[str, Any]] = []
    stale_records = 0
    for symbol in sorted(candidate_codes - listed):
        primary, reasons, stale = _primary_reason(
            symbol, candidates[symbol], records, now=now, max_age=max_age
        )
        stale_records += stale
        by_reason[primary] += 1
        not_listed.append(
            {"symbol": symbol, "primary_reason": primary, "reasons": reasons}
        )
    in_list_not_candidate = sorted(listed - candidate_codes)
    return {
        "candidate_and_listed": len(candidate_codes & listed),
        "in_list_not_candidate": {
            "total": len(in_list_not_candidate),
            "symbols": in_list_not_candidate,
        },
        "candidate_not_in_list": {
            "total": len(not_listed),
            "by_reason": by_reason,
            "rows": not_listed,
        },
        "stale_records_treated_as_unknown": stale_records,
    }


def summarize_list(
    list_rows: Iterable[tuple[str, str, datetime]],
) -> tuple[frozenset[str], dict[str, Any]]:
    """Return ``(listed symbols, list metadata)`` from ``(symbol, source, asof)`` rows."""
    symbols: set[str] = set()
    sources: set[str] = set()
    asofs: list[datetime] = []
    for symbol, source, asof in list_rows:
        symbols.add(symbol)
        sources.add(source)
        asofs.append(asof)
    meta: dict[str, Any] = {
        "state": "imported" if symbols else "not_imported",
        "rows": len(symbols),
        "list_sources": sorted(sources),
        "list_asof_min": min(asofs).isoformat() if asofs else None,
        "list_asof_max": max(asofs).isoformat() if asofs else None,
    }
    return frozenset(symbols), meta


def _truncate(rows: list[Any], first_n: int) -> list[Any]:
    return rows[:first_n]


def build_report(
    *,
    snapshot: SnapshotLoad,
    candidates: SnapshotLoad,
    records: Mapping[str, Mapping[str, FlagRecord]],
    list_rows: Iterable[tuple[str, str, datetime]],
    now: datetime,
    first_n: int,
    snapshot_name: str,
    candidates_name: str,
    max_age: timedelta = FLAG_MAX_AGE,
) -> dict[str, Any]:
    listed, list_meta = summarize_list(list_rows)
    flags = compare_snapshot(snapshot.rows, records, now=now, max_age=max_age)
    for category in COMPARED_CATEGORIES:
        block = flags["categories"][category]
        block["disagreements"] = _truncate(block["disagreements"], first_n)
    list_cmp = compare_list(listed, candidates.rows, records, now=now, max_age=max_age)
    list_cmp["in_list_not_candidate"]["symbols"] = _truncate(
        list_cmp["in_list_not_candidate"]["symbols"], first_n
    )
    list_cmp["candidate_not_in_list"]["rows"] = _truncate(
        list_cmp["candidate_not_in_list"]["rows"], first_n
    )
    return {
        "as_of": now.isoformat(),
        "max_age_hours": int(max_age.total_seconds() // 3600),
        "first_n": first_n,
        "snapshot": {
            "file": snapshot_name,
            "rows": len(snapshot.rows),
            "invalid_code_rows": snapshot.invalid_code_rows,
        },
        "stored_flag_agreement": flags,
        "krx_after_list": list_meta,
        "candidates": {
            "file": candidates_name,
            "rows": len(candidates.rows),
            "invalid_code_rows": candidates.invalid_code_rows,
            "also_in_list": list_cmp["candidate_and_listed"],
        },
        "list_vs_candidates": {
            "in_list_not_candidate": list_cmp["in_list_not_candidate"],
            "candidate_not_in_list": list_cmp["candidate_not_in_list"],
            "stale_records_treated_as_unknown": list_cmp[
                "stale_records_treated_as_unknown"
            ],
        },
    }
