"""Resolve unknown Binance Spot Demo intent orders from the broker (hk 8793).

Preview by default: it reads and prints, and writes nothing. ``--commit`` books what the
broker's order lookup plus ``myTrades`` prove, through hk 8701's reconcile. It never
sends, cancels or amends, and never resends a key.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Sequence
from dataclasses import asdict


async def _run(commit: bool, limit: int, after_id: int) -> int:
    from app.core.db import AsyncSessionLocal
    from app.services.execution_intent_gateway.binance_demo_forwarder import (
        default_service,
    )
    from app.services.execution_intent_gateway.binance_demo_reads import (
        SqlBinanceDemoReads,
    )
    from app.services.execution_intent_gateway.binance_demo_resolver import (
        resolve_unknown_children,
    )

    service = default_service()
    reads = SqlBinanceDemoReads(AsyncSessionLocal)
    resolutions, cursor = await resolve_unknown_children(
        AsyncSessionLocal,
        service.reconcile,
        reads.account_ref,
        apply=commit,
        limit=limit,
        after_id=after_id,
    )
    print(
        json.dumps(
            {
                "commit": commit,
                "count": len(resolutions),
                "next_after_id": cursor,
                "resolutions": [asdict(r) for r in resolutions],
            },
            default=str,
        )
    )
    return 1 if any(r.outcome == "unresolved" for r in resolutions) else 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--commit", action="store_true")
    parser.add_argument("--limit", type=int, default=50)
    parser.add_argument(
        "--after-id",
        type=int,
        default=0,
        help="resume past the children an earlier run left unresolved",
    )
    args = parser.parse_args(argv)
    return asyncio.run(_run(args.commit, args.limit, args.after_id))


if __name__ == "__main__":
    sys.exit(main())
