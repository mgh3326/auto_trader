"""Collect one KRX short-selling session for every requested market (hk 7302).

All markets are fetched and parsed before anything is written. If any market fails,
or any market reports no rows, the whole session is left unwritten: a half-written
day would read as a complete cross-section it is not. A reported zero is kept as a
zero; a missing value is NULL with a reason.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.krx_short_daily.errors import KrxShortError
from app.services.krx_short_daily.parse import parse_short_payload
from app.services.krx_short_daily.spec import MARKETS
from app.services.krx_short_daily.store import insert_short_daily

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_NO_ROWS = 4


def _payload_sha256(payload: object) -> str:
    """Hash of the exact response, so a dry-run can be matched to a later commit."""
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _exit_code(status: str) -> int:
    return {"ok": EXIT_OK, "no_rows": EXIT_NO_ROWS}.get(status, EXIT_FAILED)


def _cross_market_overlap(rows: Sequence[dict[str, Any]]) -> int:
    """Count symbols that appear under more than one market in the same session."""
    markets_by_symbol: dict[str, set[str]] = {}
    for row in rows:
        markets_by_symbol.setdefault(row["symbol"], set()).add(row["market"])
    return sum(1 for markets in markets_by_symbol.values() if len(markets) > 1)


def _split_mismatch_count(rows: Sequence[dict[str, Any]]) -> int:
    return sum(
        1
        for row in rows
        if any(key.startswith("_uptick_split_") for key in row["field_reasons"])
    )


async def collect_short_daily(
    *,
    session_date: date,
    markets: Sequence[str] = MARKETS,
    client: Any,
    session: AsyncSession | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> dict[str, Any]:
    """Fetch, validate and (with a session) insert one session's cross-section."""
    market_results: dict[str, dict[str, Any]] = {}
    rows: list[dict[str, Any]] = []
    for market in markets:
        try:
            payload = await client.fetch_day(market, session_date)
            payload_sha256 = _payload_sha256(payload)
            parsed = parse_short_payload(
                payload, market=market, session_date=session_date
            )
        except KrxShortError as exc:
            market_results[market] = {"status": "failed", "error_code": exc.code}
            continue

        if parsed.provider_rows == 0:
            market_results[market] = {"status": "no_rows"}
            continue
        if not parsed.rows:
            market_results[market] = {"status": "failed", "error_code": "all_rejected"}
            continue
        market_results[market] = {
            "status": "ok",
            "payload_sha256": payload_sha256,
            "provider_rows": parsed.provider_rows,
            "rows": len(parsed.rows),
            "rejected": dict(parsed.rejected),
            "split_mismatch_rows": _split_mismatch_count(parsed.rows),
            "provider_time_raw": parsed.provider_time_raw,
            "provider_time_reason": parsed.provider_time_reason,
        }
        rows.extend(parsed.rows)

    statuses = {entry["status"] for entry in market_results.values()}
    overlap = _cross_market_overlap(rows)
    error_code: str | None = None
    if "failed" in statuses:
        status = "failed"
    elif "no_rows" in statuses:
        status = "no_rows"
    elif overlap:
        # A symbol in two markets means the screen ignored the market id; the day is not
        # a valid cross-section and must not be written (the table cannot be corrected).
        status = "failed"
        error_code = "cross_market_duplicate"
    else:
        status = "ok"

    result: dict[str, Any] = {
        "status": status,
        "exit_code": _exit_code(status),
        "session_date": session_date,
        "markets": market_results,
        "rows": len(rows),
        "overlap_symbols": overlap,
        "dry_run": session is None,
        "inserted": None,
    }
    if error_code is not None:
        result["error_code"] = error_code
    if status != "ok" or session is None:
        return result

    received_at = clock()
    result["inserted"] = await insert_short_daily(
        session, rows=rows, first_received_at=received_at
    )
    result["first_received_at"] = received_at
    return result
