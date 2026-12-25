"""Collect OpenDART and Naver financial data. Database writes require --commit."""

import argparse
import asyncio
import json
import logging
import re
from collections import Counter, defaultdict
from collections.abc import Mapping
from datetime import datetime

import httpx

from app.core.timezone import KST
from app.services.financial_data.providers import (
    DART_SOURCE,
    NAVER_INTEGRATION_URL,
    NAVER_SOURCE,
    ProviderError,
    dart_fiscal_month,
    fetch_dart_page,
    get_json,
    naver_page,
)
from app.services.financial_data.writer import FinancialDataWriter
from app.services.fnguide_consensus.parser import ParsedPage


class DartBudget:
    def __init__(self, limit: int) -> None:
        self.limit = limit
        self.calls = 1  # Reserve a call for the corporate-code registry.

    async def __call__(self) -> None:
        if self.calls >= self.limit:
            raise ProviderError("dart_stop_budget")
        self.calls += 1
        await asyncio.sleep(0.25)


def rotated_universe(symbols: list[str], now: datetime) -> list[str]:
    if not symbols:
        return []
    offset = (now.toordinal() * 397 + now.hour * 173) % len(symbols)
    return symbols[offset:] + symbols[:offset]


#: errors that stop a whole source or the registry: the run always fails on them (hk 10448)
_RUN_STOPPING_ERRORS = frozenset(
    {"error_dart_registry", "error_http_429", "error_naver_http_429"}
)
#: per-symbol errors tolerated up to max(this, 1% of symbols) before the run fails
_PER_SYMBOL_ERROR_FLOOR = 5


def exit_code_for(counts: Mapping[str, int]) -> int:
    """0 or 1 for a finished run from its counters (hk 10448 D).

    1 when no symbol was processed, when a source stopped (``dart_stop_*``, ``http_429``
    from either source, the corporate-code registry), or when the other ``error_*``
    counters total more than ``max(5, symbols // 100)``. Otherwise 0.
    """
    symbols = counts.get("symbols", 0)
    if symbols <= 0:
        return 1
    per_symbol = 0
    for key, count in counts.items():
        if not key.startswith("error_") or count <= 0:
            continue
        if key in _RUN_STOPPING_ERRORS or key.startswith("error_dart_stop_"):
            return 1
        per_symbol += count
    return int(per_symbol > max(_PER_SYMBOL_ERROR_FLOOR, symbols // 100))


async def run(args: argparse.Namespace) -> int:
    from app.core.config import settings
    from app.core.db import AsyncSessionLocal
    from app.services.fnguide_consensus.universe import load_kr_stock_symbols
    from app.services.market_events.dart_helpers import fetch_dart_corp_registry

    counts: Counter[str] = Counter()
    async with AsyncSessionLocal() as session:
        universe = await load_kr_stock_symbols(session)
    symbols = universe.symbols
    if args.symbols:
        if missing := set(args.symbols) - set(symbols):
            print(json.dumps({"inactive_or_unsupported": sorted(missing)}))
            return 1
        symbols = sorted(set(args.symbols))
    else:
        symbols = rotated_universe(symbols, datetime.now(KST))
    symbols = symbols[: args.limit]
    counts["symbols"] = len(symbols)
    counts["excluded_non_numeric"] = universe.excluded_non_numeric
    codes: dict[str, set[str]] = defaultdict(set)
    dart_enabled = args.source != NAVER_SOURCE
    budget = DartBudget(args.dart_budget)
    if dart_enabled:
        registry = await fetch_dart_corp_registry()
        if registry is None:
            counts["error_dart_registry"] += 1
            dart_enabled = False
        for matches in (registry or {}).values():
            for row in matches:
                if re.fullmatch(r"[0-9]{8}", row["corp_code"]):
                    codes[row["stock_code"]].add(row["corp_code"])

    async def save(source: str, page: ParsedPage | None) -> None:
        if page is None:
            counts[f"{source}_no_data"] += 1
            return
        counts[f"{source}_pages"] += 1
        counts[f"{source}_facts"] += page.value_count
        if source == DART_SOURCE and page.conflicting_facts:
            counts["opendart_conflicting_facts"] += page.conflicting_facts
        if args.commit:
            async with AsyncSessionLocal.begin() as session:
                result = await FinancialDataWriter(session, source=source).write_page(
                    page
                )
            counts[f"{source}_inserted"] += int(result.inserted)
            if result.unchanged:
                counts["opendart_unchanged"] += 1

    today = datetime.now(KST).date()
    # Refresh the prior fiscal year and all ended interim periods of this year.
    reports = [(today.year - 1, "11011")]
    reports.extend(
        (today.year, code)
        for month, code in (
            (3, "11013"),
            (6, "11012"),
            (9, "11014"),
        )
        if month < today.month
    )

    naver_enabled = args.source != DART_SOURCE
    async with httpx.AsyncClient(timeout=12) as client:
        for symbol in symbols:
            if naver_enabled:
                url = NAVER_INTEGRATION_URL.format(code=symbol)
                try:
                    payload, received = await get_json(client, url)
                    await save(NAVER_SOURCE, naver_page(symbol, payload, received))
                except ProviderError as exc:
                    counts[f"error_naver_{exc}"] += 1
                    if str(exc) == "http_429":
                        naver_enabled = False
                await asyncio.sleep(0.25)
            if not dart_enabled:
                continue
            if len(codes[symbol]) != 1:
                counts["opendart_missing_or_ambiguous_corp_code"] += 1
                continue
            corp_code = next(iter(codes[symbol]))
            try:
                await budget()
                fiscal_month = await dart_fiscal_month(
                    client, settings.opendart_api_key, symbol, corp_code
                )
                if fiscal_month != "12":
                    counts["opendart_unsupported_fiscal_calendar"] += 1
                    continue
                for year, report in reports:
                    page = await fetch_dart_page(
                        client,
                        settings.opendart_api_key,
                        symbol,
                        corp_code,
                        year,
                        report,
                        budget,
                    )
                    await save(DART_SOURCE, page)
            except ProviderError as exc:
                counts[f"error_{exc}"] += 1
                if str(exc).startswith("dart_stop_") or str(exc) == "http_429":
                    dart_enabled = False
    if args.source != NAVER_SOURCE:
        counts["dart_budget_used"] = budget.calls
    print(json.dumps({"commit": args.commit, **counts}, sort_keys=True))
    return exit_code_for(counts)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--commit", action="store_true")
    parser.add_argument(
        "--source", choices=("all", DART_SOURCE, NAVER_SOURCE), default="all"
    )
    parser.add_argument("--symbols", nargs="+")
    parser.add_argument("--limit", type=int, default=3500)
    parser.add_argument("--dart-budget", type=int, default=19_000)
    args = parser.parse_args()
    if not 1 <= args.limit <= 3500 or not 2 <= args.dart_budget <= 19_000:
        parser.error("--limit must be 1..3500 and --dart-budget 2..19000")
    # HTTP client INFO records contain the OpenDART query string.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    try:
        return asyncio.run(run(args))
    except Exception as exc:
        print(json.dumps({"fatal_error": type(exc).__name__}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
