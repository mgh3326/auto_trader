"""Manual commands for upbit-support-ladder-v1. No scheduler, no orders, no DB.

python -m research.upbit_support_ladder.cli fetch --root DIR --dataset perf|repro
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime
from pathlib import Path

from . import fetch as fetch_mod
from .public_http import make_urllib_fetch, with_retries

# perf dataset window: ends at KST 2026-12-05 00:00 so no bar of the event day
# is ever on disk next to the performance data.
WINDOWS = {
    "perf": (
        datetime(2025, 6, 24, 0, 0, tzinfo=UTC),
        datetime(2026, 12, 4, 15, 0, tzinfo=UTC),
    ),
    "repro": (
        datetime(2026, 12, 4, 15, 0, tzinfo=UTC),
        datetime(2026, 12, 8, 15, 0, tzinfo=UTC),
    ),
}
DEFAULT_MARKETS = ("KRW-BTC", "KRW-ETH", "KRW-SOL", "KRW-XRP", "KRW-LINK")


def _cmd_fetch(args: argparse.Namespace) -> int:
    start, end = WINDOWS[args.dataset]
    fetch = with_retries(make_urllib_fetch(), attempts=6, base_delay=2.0)
    manifest = fetch_mod.collect(
        fetch,
        Path(args.root),
        start,
        end,
        markets=list(args.market or DEFAULT_MARKETS),
        dataset=f"upbit-support-ladder-{args.dataset}",
        workers=args.workers,
        pacer=fetch_mod.Pacer(args.interval),
        progress=lambda m: print(m, file=sys.stderr, flush=True),
    )
    print(
        f"markets={len(manifest['markets'])} failures={len(manifest['failures'])}",
        file=sys.stderr,
    )
    return 1 if manifest["failures"] else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="research.upbit_support_ladder.cli")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_fetch = sub.add_parser("fetch")
    p_fetch.add_argument("--root", required=True)
    p_fetch.add_argument("--dataset", choices=sorted(WINDOWS), required=True)
    p_fetch.add_argument("--market", action="append")
    p_fetch.add_argument("--workers", type=int, default=4)
    p_fetch.add_argument("--interval", type=float, default=0.12)
    p_fetch.set_defaults(func=_cmd_fetch)
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
