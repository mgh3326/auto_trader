"""hk 8211 level-plan mock executor CLI (manual, no scheduler registration).

One invocation is one pass (``--once``): read the latest ``binance`` level-plan
batch, reconcile the mock journal with the venue, and act on each plan.
``--dry-run`` (default) reads plans, journal and quotes and prints decisions; it
writes nothing and sends nothing. ``--confirm`` additionally needs
``LEVEL_PLAN_MOCK_EXECUTOR_ENABLED="true"`` and the existing Binance spot demo
gates. Every gate refuses before any DB or network access.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from app.services.level_plan_mock_executor.adapter import build_binance_spot_adapter
from app.services.level_plan_mock_executor.constants import (
    VENUE_BINANCE_SPOT_DEMO,
    assert_limits_locked,
    require_executor_enabled,
)
from app.services.level_plan_mock_executor.runner import (
    Executor,
    RunAborted,
    read_binance_plans,
)
from app.services.mock_strategy.recorder import MockStrategyRecorder


async def run(*, confirm: bool) -> dict:
    require_executor_enabled()
    assert_limits_locked()
    adapter = await build_binance_spot_adapter(confirm=confirm, read_only=not confirm)
    try:
        executor = Executor(
            adapter=adapter,
            recorder=MockStrategyRecorder(),
            read_plans=read_binance_plans,
            confirm=confirm,
            dry_run=not confirm,
        )
        return await executor.run()
    finally:
        await adapter.aclose()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--venue", required=True, choices=[VENUE_BINANCE_SPOT_DEMO])
    parser.add_argument(
        "--once",
        action="store_true",
        help="single pass (the only mode; accepted for scheduler copies)",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--confirm", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        report = asyncio.run(run(confirm=args.confirm))
    except (ValueError, RunAborted) as exc:
        print(json.dumps({"error": type(exc).__name__, "detail": str(exc)}))
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    return 1 if report["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
