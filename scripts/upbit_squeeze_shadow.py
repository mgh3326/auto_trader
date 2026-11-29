#!/usr/bin/env python3
"""Manual Upbit 15-minute squeeze forward shadow recorder (hk 7246).

Usage: python -m scripts.upbit_squeeze_shadow
       python -m scripts.upbit_squeeze_shadow --markets KRW-BTC,KRW-ETH,KRW-XRP --commit

Default mode reads the shared one-minute candle store and previews the exact
append-only rows without writing. KRW-BTC is pre-registered; ETH and XRP are
labelled exploratory. This recorder has no order path and is not registered.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence

from app.services.upbit_squeeze_shadow.recorder import DEFAULT_MARKETS, run_once


def parse_markets(value: str) -> list[str]:
    markets = [part.strip().upper() for part in value.split(",") if part.strip()]
    if not markets or any(not item.startswith("KRW-") for item in markets):
        raise argparse.ArgumentTypeError("expects comma-separated KRW-* markets")
    if len(set(markets)) != len(markets):
        raise argparse.ArgumentTypeError("markets must be unique")
    return markets


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    result.add_argument("--markets", type=parse_markets, default=list(DEFAULT_MARKETS))
    mode = result.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True)
    mode.add_argument("--commit", action="store_true")
    return result


async def run(args: argparse.Namespace) -> dict:
    from app.core.db import AsyncSessionLocal

    async with AsyncSessionLocal() as session:
        return await run_once(session, markets=args.markets, commit=args.commit)


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        report = asyncio.run(run(args))
    except Exception as exc:
        print(json.dumps({"status": "error", "error": type(exc).__name__}))
        return 1
    print(json.dumps(report, sort_keys=True, default=str, ensure_ascii=False))
    return int(any("error" in market for market in report["markets"]))


if __name__ == "__main__":
    sys.exit(main())
