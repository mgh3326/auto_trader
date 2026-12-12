#!/usr/bin/env python3
"""hk 6508: FnGuide public CompanyInfo collector (manual CLI, not scheduled here).

    uv run python -m scripts.collect_fnguide_consensus \\
        [--symbols 005930,000660,028300 | --limit N] \\
        [--pages Consensus,Invest,Finance] [--dry-run | --commit] \\
        [--concurrency 2] [--interval 1.0] [--retries 2]

Source: public, login-free ``wcomp.fnguide.com/CompanyInfo/<page>?cmp_cd=<code>``
(the ``comp.fnguide.com`` URL answers 302 to it). Operator decision
``decision/2026-11-25/at-public-scraping-fnguide``. Requests run at most two at a
time and about one per second overall; a generic User-Agent is sent.

Default universe is active KR stocks on KOSPI/KOSDAQ (``kr_symbol_universe``,
``security_type='STOCK'``). ``--symbols`` skips the database entirely, so a dry run
with explicit symbols needs no DB. ``--dry-run`` (default) fetches and parses only.
``--commit`` writes one transaction per page; a same-day rerun writes zero rows.
Every figure the page gives is stored in the data-type tables
(``financial_statement_values``, ``consensus_estimates``, ``collection_observations``,
``analyst_reports``; hk 8730); a statement fact is stored again only when its value
changed. The old ``fnguide_*`` tables are no longer written.

Output: one JSON object on stdout (per-page status, reason, counts; failures by
closed kind and HTTP status only, no response bodies). Each page is committed as
it completes, so a run cut short keeps what it already stored. Exit 0 = clean,
3 = attention (isolated page failures; some pages parsed, the DAG logs and exits 0),
1 = write error, sustained transport outage, or nothing parsed, 2 = usage.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import re
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from app.core.timezone import today_kst
from app.services.fnguide_consensus.client import MAX_CONCURRENCY, FnguideClient
from app.services.fnguide_consensus.collector import (
    DEFAULT_PAGE_TIMEOUT_SECONDS,
    CollectResult,
    PageSink,
    SinkAborted,
    collect_pages,
    validate_pages,
)
from app.services.fnguide_consensus.parser import PAGES, ParsedPage

_CODE_RE = re.compile(r"[0-9]{6}")


def _parse_symbols(raw: str) -> list[str]:
    symbols = [s.strip() for s in raw.split(",") if s.strip()]
    bad = [s for s in symbols if not _CODE_RE.fullmatch(s)]
    if bad:
        raise ValueError("symbols must be six digits")
    return list(dict.fromkeys(symbols))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--symbols", default="", help="comma-separated six-digit codes")
    source.add_argument(
        "--limit", type=int, default=None, help="first N universe symbols"
    )
    parser.add_argument(
        "--pages", default=",".join(PAGES), help="Consensus,Invest,Finance"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run", action="store_true", help="fetch and parse only (default)"
    )
    mode.add_argument("--commit", action="store_true", help="write snapshots and rows")
    parser.add_argument("--concurrency", type=int, default=MAX_CONCURRENCY)
    parser.add_argument(
        "--interval", type=float, default=1.0, help="seconds between request starts"
    )
    parser.add_argument("--retries", type=int, default=2)
    parser.add_argument("--timeout", type=float, default=20.0)
    parser.add_argument(
        "--page-timeout",
        type=float,
        default=DEFAULT_PAGE_TIMEOUT_SECONDS,
        help="wall-clock seconds allowed for each page, including retries",
    )
    return parser


#: Transient write errors are retried this many times (attempts = 1 + retries).
WRITE_RETRIES = 2
#: After this many consecutive write failures the run stops and exits 1.
CONSECUTIVE_WRITE_FAILURE_LIMIT = 5
_RETRY_BACKOFF_SECONDS = 0.5
_TRANSIENT_SQLSTATES = frozenset({"40001", "40P01"})


def _is_transient_write_error(error: BaseException) -> bool:
    """Connection loss or a serialization/deadlock abort; an integrity error is not."""
    from sqlalchemy.exc import DBAPIError, OperationalError

    if isinstance(error, OperationalError):
        return True
    if isinstance(error, DBAPIError):
        if error.connection_invalidated:
            return True
        sqlstate = getattr(error.orig, "sqlstate", None) or getattr(
            error.orig, "pgcode", None
        )
        return sqlstate in _TRANSIENT_SQLSTATES
    return False


@dataclass
class _WriteState:
    consecutive_failures: int = 0


def build_page_sink(
    session: Any,
    writer: Any,
    written: list[dict[str, Any]],
    write_errors: list[dict[str, Any]],
    *,
    retries: int = WRITE_RETRIES,
    failure_limit: int = CONSECUTIVE_WRITE_FAILURE_LIMIT,
    backoff: float = _RETRY_BACKOFF_SECONDS,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> PageSink:
    """One transaction per attempt. Transient errors retry; others record at once.

    Retrying is safe: ``write_page`` is idempotent on every natural key.
    ``failure_limit`` consecutive failures raise :class:`SinkAborted`.
    """
    state = _WriteState()

    async def sink(parsed: ParsedPage) -> None:
        attempt = 0
        while True:
            attempt += 1
            try:
                async with session.begin():
                    outcome = await writer.write_page(parsed)
            except Exception as error:  # noqa: BLE001 - closed kind only
                if _is_transient_write_error(error) and attempt <= retries:
                    await sleep(backoff * attempt)
                    continue
                write_errors.append(
                    {
                        "symbol": parsed.symbol,
                        "page": parsed.page,
                        "kind": type(error).__name__,
                        "attempts": attempt,
                    }
                )
                state.consecutive_failures += 1
                if state.consecutive_failures >= failure_limit:
                    raise SinkAborted("consecutive_write_failures")
                return
            state.consecutive_failures = 0
            written.append(
                {
                    "symbol": parsed.symbol,
                    "page": parsed.page,
                    "inserted": outcome.inserted,
                    "statement_rows_written": outcome.statement_rows,
                    "statements_unchanged": outcome.statements_unchanged,
                    "estimate_rows_written": outcome.estimate_rows,
                    "report_rows_written": outcome.report_rows,
                    "attempts": attempt,
                }
            )
            return

    return sink


@contextlib.asynccontextmanager
async def _page_sink(
    enabled: bool, written: list[dict[str, Any]], write_errors: list[dict[str, Any]]
) -> AsyncIterator[PageSink | None]:
    """Yield a per-page writer (retrying, one transaction per attempt) or None for dry-run."""
    if not enabled:
        yield None
        return
    from app.core.db import AsyncSessionLocal
    from app.services.financial_data.writer import FinancialDataWriter

    async with AsyncSessionLocal() as session:
        yield build_page_sink(
            session, FinancialDataWriter(session), written, write_errors
        )


async def _load_universe(limit: int | None) -> tuple[list[str], int]:
    from app.core.db import AsyncSessionLocal
    from app.services.fnguide_consensus.universe import load_kr_stock_symbols

    async with AsyncSessionLocal() as session:
        loaded = await load_kr_stock_symbols(session, limit=limit)
    return loaded.symbols, loaded.excluded_non_numeric


def _exit_code(
    collected: CollectResult, write_errors: list[dict[str, Any]], aborted: bool
) -> int:
    """0 clean; 3 attention (isolated page failures); 1 write failure, abort, or nothing parsed."""
    if aborted or write_errors:
        return 1
    if not collected.summaries:
        return 1  # nothing parsed at all (failures only, or an empty universe)
    if collected.failures:
        return 3
    return 0


async def _run(args: argparse.Namespace) -> int:
    pages = validate_pages(args.pages.split(","))
    excluded = 0
    if args.symbols:
        symbols = _parse_symbols(args.symbols)
        universe_source = "explicit"
    else:
        symbols, excluded = await _load_universe(args.limit)
        universe_source = "kr_symbol_universe"
    observed = today_kst()

    written: list[dict[str, Any]] = []
    write_errors: list[dict[str, Any]] = []
    aborted_reason: str | None = None
    collected = CollectResult()
    async with _page_sink(args.commit, written, write_errors) as sink:
        try:
            async with FnguideClient(
                min_interval=args.interval,
                concurrency=args.concurrency,
                retries=args.retries,
                timeout=args.timeout,
            ) as client:
                collected = await collect_pages(
                    client,
                    symbols,
                    pages,
                    observed,
                    on_parsed=sink,
                    page_timeout=args.page_timeout,
                    max_in_flight=args.concurrency,
                )
                aborted_reason = collected.aborted
        except SinkAborted as aborted:
            aborted_reason = aborted.reason
            if aborted.partial is not None:
                collected = aborted.partial

    existing_daily_keys = [entry for entry in written if not entry["inserted"]]
    report = {
        "mode": "commit" if args.commit else "dry-run",
        "observed_date": observed.isoformat(),
        "universe": universe_source,
        "universe_excluded_non_numeric": excluded,
        "symbols": len(symbols),
        "pages_requested": list(pages),
        "aborted": aborted_reason,
        "parsed": collected.summaries,
        "failures": [
            {
                "symbol": f.symbol,
                "page": f.page,
                "kind": f.kind,
                "http_status": f.http_status,
            }
            for f in collected.failures
        ],
        "written": written,
        "write_errors": write_errors,
        "totals": {
            "parsed_pages": len(collected.summaries),
            "no_values_pages": sum(
                1 for s in collected.summaries if s["status"] == "no_values"
            ),
            "statement_facts": sum(s["statement_facts"] for s in collected.summaries),
            "estimate_facts": sum(s["estimate_facts"] for s in collected.summaries),
            "report_rows": sum(s["report_rows"] for s in collected.summaries),
            "failed_pages": len(collected.failures),
            "existing_daily_skipped_pages": len(existing_daily_keys),
            "existing_daily_skipped_symbols": len(
                {entry["symbol"] for entry in existing_daily_keys}
            ),
            "statement_rows_written": sum(w["statement_rows_written"] for w in written),
            "statements_unchanged": sum(w["statements_unchanged"] for w in written),
        },
    }
    json.dump(report, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
    return _exit_code(collected, write_errors, aborted=aborted_reason is not None)


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        return asyncio.run(_run(args))
    except ValueError as error:
        print(f"usage error: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
