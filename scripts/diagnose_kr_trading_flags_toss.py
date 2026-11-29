#!/usr/bin/env python3
"""Read-only difference report: stored KR trading flags and the #925 list vs a Toss snapshot.

SELECT-only, READ ONLY transaction, 8 s statement timeout. It writes nothing and
never replaces the #925 after-market list. The Toss snapshot is an unofficial
web export; treat its disagreements as leads to check, not as facts.

Exit 0: report printed. Exit 1: the snapshot, the candidates or the database
could not be read (the output says which, without any DSN or path detail).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select, text

from app.core.cli import setup_logging_and_sentry
from app.core.db import engine
from app.models.kr_trading_flags import KRSymbolTradingFlag
from app.models.krx_after_market_eligibility import KrxAfterMarketEligibility
from app.services.kr_trading_flags import snapshot_diff as diff
from app.services.kr_trading_flags.store import FlagRecord

logger = logging.getLogger(__name__)

DEFAULT_FIRST_N = 20
MAX_FIRST_N = 500


async def load_database_state() -> tuple[
    dict[str, dict[str, FlagRecord]], list[tuple[str, str, datetime]]
]:
    async with engine.connect() as conn:
        conn = await conn.execution_options(postgresql_readonly=True)
        async with conn.begin():
            await conn.execute(
                text("SELECT set_config('statement_timeout', '8000', true)")
            )
            flag_rows = (
                await conn.execute(
                    select(
                        KRSymbolTradingFlag.symbol,
                        KRSymbolTradingFlag.category,
                        KRSymbolTradingFlag.state,
                        KRSymbolTradingFlag.raw_code,
                        KRSymbolTradingFlag.reason_code,
                        KRSymbolTradingFlag.effective_date,
                        KRSymbolTradingFlag.source,
                        KRSymbolTradingFlag.observed_at,
                    )
                )
            ).all()
            list_rows = (
                await conn.execute(
                    select(
                        KrxAfterMarketEligibility.symbol,
                        KrxAfterMarketEligibility.list_source,
                        KrxAfterMarketEligibility.list_asof,
                    )
                )
            ).all()
    records: dict[str, dict[str, FlagRecord]] = {}
    for symbol, category, state, raw_code, reason, eff, source, observed in flag_rows:
        records.setdefault(symbol, {})[category] = FlagRecord(
            category=category,
            state=state,
            raw_code=raw_code,
            reason_code=reason,
            effective_date=eff,
            source=source,
            observed_at=observed,
        )
    return records, [(s, src, asof) for s, src, asof in list_rows]


async def run(snapshot_path: Path, candidates_path: Path, first_n: int) -> int:
    now = datetime.now(UTC)
    try:
        snapshot = diff.parse_snapshot(snapshot_path)
        candidates = diff.parse_snapshot(candidates_path)
        records, list_rows = await load_database_state()
        report = diff.build_report(
            snapshot=snapshot,
            candidates=candidates,
            records=records,
            list_rows=list_rows,
            now=now,
            first_n=first_n,
            snapshot_name=snapshot_path.name,
            candidates_name=candidates_path.name,
        )
    except diff.SnapshotFormatError as exc:
        print(
            json.dumps({"status": "invalid_input", "error": str(exc)}, sort_keys=True)
        )
        return 1
    except Exception as exc:  # noqa: BLE001 — a failed diagnostic must be visible
        print(
            json.dumps(
                {"status": "unavailable", "error_class": type(exc).__name__},
                sort_keys=True,
            )
        )
        return 1
    finally:
        try:
            await engine.dispose()
        except Exception as exc:  # noqa: BLE001 — cleanup errors stay sanitized
            logger.error("engine dispose failed: %s", type(exc).__name__)
    print(json.dumps(report, sort_keys=True, ensure_ascii=False))
    return 0


def _positive_bounded(value: str) -> int:
    number = int(value)
    if not 1 <= number <= MAX_FIRST_N:
        raise argparse.ArgumentTypeError(f"must be 1..{MAX_FIRST_N}")
    return number


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Read-only: stored KR trading flags and the #925 list vs a Toss snapshot."
    )
    parser.add_argument("--snapshot", type=Path, required=True, help="Toss flags CSV")
    parser.add_argument(
        "--candidates", type=Path, required=True, help="rule-level candidate CSV"
    )
    parser.add_argument(
        "--first-n",
        type=_positive_bounded,
        default=DEFAULT_FIRST_N,
        help=f"rows to print per list (1..{MAX_FIRST_N}, default {DEFAULT_FIRST_N})",
    )
    return parser.parse_args(argv)


if __name__ == "__main__":
    setup_logging_and_sentry(service_name="kr-trading-flags-toss-diff")
    args = parse_args(sys.argv[1:])
    raise SystemExit(asyncio.run(run(args.snapshot, args.candidates, args.first_n)))
