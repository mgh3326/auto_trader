"""Manual Binance USD-M public WS versus REST quote shadow recorder."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from pathlib import Path

from app.services.brokers.binance.usdm_quote_shadow.collector import (
    CollectorDisabled,
    JsonlRecorder,
    UsdmQuoteCompareCollector,
    require_enabled,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--duration", type=float, help="run until duration seconds elapse"
    )
    mode.add_argument(
        "--once", action="store_true", help="record one on-demand comparison"
    )
    parser.add_argument(
        "--record-dir",
        type=Path,
        default=Path("data/records/binance_usdm_quote_compare"),
        help="append-only JSONL output directory",
    )
    return parser


async def _run(args: argparse.Namespace) -> int:
    try:
        require_enabled(os.environ)
    except CollectorDisabled as exc:
        print(str(exc), file=sys.stderr)
        return 2
    if args.duration is not None and args.duration <= 0:
        print("--duration must be positive", file=sys.stderr)
        return 2
    collector = UsdmQuoteCompareCollector(JsonlRecorder(args.record_dir))
    try:
        await collector.run(duration_s=args.duration, once=args.once)
    except Exception as exc:  # public read-only collector reports a bounded error
        print(f"collector stopped: {type(exc).__name__}", file=sys.stderr)
        return 1
    print(
        "recording finished: "
        f"rows={collector.stats['rows']} frames={collector.stats['frames']} "
        f"reconnects={collector.stats['reconnects']} errors={collector.stats['errors']}"
    )
    return 0


def main() -> int:
    args = build_parser().parse_args()
    return asyncio.run(_run(args))


if __name__ == "__main__":
    raise SystemExit(main())
