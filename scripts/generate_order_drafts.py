#!/usr/bin/env python3
"""Fill the order draft box from the latest level plans (hk 8546).

``python -m scripts.generate_order_drafts --markets kr kr_nxt us upbit`` reads
each market's newest level-plan batch and prints the drafts it would save and
withdraw; ``--commit`` writes them. Refuses unless ``ORDER_DRAFTS_ENABLED`` is
exactly ``"true"``. Saving a draft places no order and creates no proposal; no
schedule is registered here.

Exit 0 = every market ran, 1 = at least one market failed, 2 = refused.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from collections.abc import Sequence

from app.services import order_draft_generator


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate order drafts (dry-run by default)."
    )
    parser.add_argument(
        "--markets",
        nargs="+",
        choices=order_draft_generator.GENERATOR_MARKETS,
        default=list(order_draft_generator.GENERATOR_MARKETS),
    )
    parser.add_argument("--commit", action="store_true", help="Write the drafts.")
    return parser.parse_args(argv)


async def run(args: argparse.Namespace, *, session_factory) -> tuple[int, dict]:
    report = await order_draft_generator.generate(
        session_factory, tuple(dict.fromkeys(args.markets)), commit=args.commit
    )
    return (1 if report["failures"] else 0), report


async def _main(args: argparse.Namespace) -> int:
    from app.core.config import settings

    if settings.ORDER_DRAFTS_ENABLED is not True:
        print(json.dumps({"status": "refused", "reason": "order_drafts_disabled"}))
        return 2
    from app.core.db import AsyncSessionLocal

    code, report = await run(args, session_factory=AsyncSessionLocal)
    print(json.dumps(report, ensure_ascii=False, sort_keys=True, default=str))
    return code


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    from app.core.cli import setup_logging_and_sentry

    setup_logging_and_sentry(service_name="generate_order_drafts")
    return asyncio.run(_main(args))


if __name__ == "__main__":
    raise SystemExit(main())
