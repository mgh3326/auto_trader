"""Collect KR short/lending/credit rows for a list of symbols (hk 7288).

Per symbol: fetch every endpoint (paged, paced), then either report a failure or
truncation (nothing written) or map the rows and hand them to the writer. One symbol's
failure never stops the others; the report names each non-ok symbol by error class.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from app.services.kr_short_credit.fetch import (
    PAGE_COUNT,
    STATUS_FAILED,
    STATUS_OK,
    STATUS_TRUNCATED,
    RequestPacer,
    TrendReadView,
    fetch_symbol,
    utc_now,
)
from app.services.kr_short_credit.rows import SymbolRows, build_symbol_rows

WriteRows = Callable[[SymbolRows], Awaitable[dict[str, int]]]


async def collect(
    *,
    view: TrendReadView,
    symbols: list[str],
    pacer: RequestPacer,
    count: int = PAGE_COUNT,
    max_pages: int = 1,
    write: WriteRows | None = None,
    now: Callable[[], datetime] = utc_now,
) -> dict[str, Any]:
    """Fetch and (when ``write`` is given) store rows; returns a JSON-safe summary."""
    status_counts = {STATUS_OK: 0, STATUS_TRUNCATED: 0, STATUS_FAILED: 0}
    rows_by_table: dict[str, int] = {}
    inserted_by_table: dict[str, int] = {}
    failures: list[dict[str, str]] = []
    truncated: list[dict[str, Any]] = []

    for symbol in symbols:
        fetched = await fetch_symbol(
            view,
            symbol,
            pacer=pacer,
            count=count,
            max_pages=max_pages,
            now=now,
        )
        if fetched.status == STATUS_FAILED:
            status_counts[STATUS_FAILED] += 1
            failures.append(
                {"symbol": symbol, "error_class": fetched.error_class or ""}
            )
            continue
        if fetched.status == STATUS_TRUNCATED:
            status_counts[STATUS_TRUNCATED] += 1
            truncated.append(
                {"symbol": symbol, "endpoints": list(fetched.truncated_endpoints)}
            )
            continue
        try:
            rows = build_symbol_rows(
                symbol=symbol,
                short_selling=fetched.endpoints["short_selling"].records,
                securities_lending=fetched.endpoints["securities_lending"].records,
                credit_trades=fetched.endpoints["credit_trades"].records,
                received_at={
                    name: fetched.endpoints[name].received_at
                    for name in ("short_selling", "securities_lending", "credit_trades")
                },
            )
        except Exception as exc:
            status_counts[STATUS_FAILED] += 1
            failures.append({"symbol": symbol, "error_class": type(exc).__name__})
            continue
        for table, n in rows.counts().items():
            rows_by_table[table] = rows_by_table.get(table, 0) + n
        if write is not None:
            try:
                inserted = await write(rows)
            except Exception as exc:
                status_counts[STATUS_FAILED] += 1
                failures.append({"symbol": symbol, "error_class": type(exc).__name__})
                continue
            for table, n in inserted.items():
                inserted_by_table[table] = inserted_by_table.get(table, 0) + n
        status_counts[STATUS_OK] += 1

    return {
        "symbols": len(symbols),
        "status": status_counts,
        "rows": rows_by_table,
        "inserted": inserted_by_table if write is not None else None,
        "latest_page_only": max_pages == 1,
        "failures": failures,
        "truncated": truncated,
    }
