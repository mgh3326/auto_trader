#!/usr/bin/env python3
"""Manual Upbit 15-minute squeeze forward shadow recorder (hk 7266).

Usage: python -m scripts.upbit_squeeze_shadow
       python -m scripts.upbit_squeeze_shadow --markets KRW-BTC,KRW-ETH,KRW-XRP --commit

Default mode checks committed coverage and candle inputs read-only. All modes
report operational status only. Activate explicitly with --activate before
recording. KRW-BTC is pre-registered. ETH and XRP are exploratory.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence

from app.services.upbit_squeeze_shadow.recorder import (
    DEFAULT_MARKETS,
    SUPPORTED_MARKETS,
    activate,
    operational_summary,
    run_once,
)


def parse_markets(value: str) -> list[str]:
    markets = [part.strip().upper() for part in value.split(",") if part.strip()]
    if not markets or not set(markets) <= SUPPORTED_MARKETS:
        raise argparse.ArgumentTypeError(
            "expects supported markets: KRW-BTC,KRW-ETH,KRW-XRP"
        )
    if len(set(markets)) != len(markets):
        raise argparse.ArgumentTypeError("markets must be unique")
    return markets


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    result.add_argument("--markets", type=parse_markets, default=list(DEFAULT_MARKETS))
    mode = result.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run", action="store_true", help="Read-only operational check (default)"
    )
    mode.add_argument(
        "--commit",
        action="store_true",
        help="Record certified observations and settle eligible labels",
    )
    mode.add_argument(
        "--activate",
        action="store_true",
        help="Write the activation receipt by the registered cutoff",
    )
    return result


async def run(args: argparse.Namespace) -> dict:
    from app.core.db import AsyncSessionLocal

    async with AsyncSessionLocal() as session:
        if args.activate:
            return await activate(session)
        return await run_once(session, markets=args.markets, commit=args.commit)


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        report = asyncio.run(run(args))
    except Exception as exc:
        print(json.dumps({"status": "error", "error": type(exc).__name__}))
        return 1
    summary = operational_summary(report)
    print(json.dumps(summary, sort_keys=True, ensure_ascii=False))
    return int(summary["status"] == "error")


if __name__ == "__main__":
    sys.exit(main())
