"""hk 8211 level-plan mock executor CLI (manual, no scheduler registration).

One invocation is one pass (``--once``): read the latest level-plan batch of the
venue (``binance_spot_demo`` -> ``binance``, ``alpaca_paper`` -> ``us``),
reconcile the mock journal with the venue, and act on each plan. ``--dry-run``
(default) reads plans, journal and quotes and prints decisions; it writes
nothing and sends nothing. ``--confirm`` additionally needs
``LEVEL_PLAN_MOCK_EXECUTOR_ENABLED="true"`` and the venue's existing gates
(Binance spot demo, or ``MOCK_STRATEGY_US_ENABLED`` plus
``ALPACA_PAPER_AUTOMATED_SUBMIT_ENABLED`` with the exact paper URL and expected
account suffixes). Every gate refuses before any DB or network access.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from app.services.brokers.alpaca.exceptions import (
    AlpacaPaperConfigurationError,
    AlpacaPaperEndpointError,
)
from app.services.level_plan_mock_executor.adapter import build_binance_spot_adapter
from app.services.level_plan_mock_executor.alpaca_adapter import (
    build_alpaca_paper_adapter,
)
from app.services.level_plan_mock_executor.constants import (
    VENUE_ALPACA_PAPER,
    VENUE_BINANCE_SPOT_DEMO,
    assert_limits_locked,
    require_executor_enabled,
)
from app.services.level_plan_mock_executor.runner import (
    Executor,
    RunAborted,
    read_binance_plans,
    read_us_plans,
)
from app.services.level_plan_mock_executor.journal import validate_arm
from app.services.mock_strategy.recorder import MockStrategyRecorder

VENUES = (VENUE_BINANCE_SPOT_DEMO, VENUE_ALPACA_PAPER)


async def run(
    *, confirm: bool, venue: str = VENUE_BINANCE_SPOT_DEMO, arm: str | None = None
) -> dict:
    require_executor_enabled()
    assert_limits_locked()
    validate_arm(arm)  # before any network
    if venue == VENUE_ALPACA_PAPER:
        adapter = await build_alpaca_paper_adapter(
            confirm=confirm, read_only=not confirm
        )
        read_plans = read_us_plans
    elif venue == VENUE_BINANCE_SPOT_DEMO:
        adapter = await build_binance_spot_adapter(
            confirm=confirm, read_only=not confirm
        )
        read_plans = read_binance_plans
    else:
        raise ValueError(f"unsupported venue {venue!r}")
    try:
        executor = Executor(
            adapter=adapter,
            recorder=MockStrategyRecorder(),
            read_plans=read_plans,
            confirm=confirm,
            dry_run=not confirm,
            arm=arm,
        )
        return await executor.run()
    finally:
        await adapter.aclose()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--venue", required=True, choices=list(VENUES))
    parser.add_argument(
        "--arm",
        default=None,
        help="optional comparison-arm label ([a-z0-9_]{1,24}); an arm only sees "
        "its own journal legs and its strategy id gains the label",
    )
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
        report = asyncio.run(
            run(confirm=args.confirm, venue=args.venue, arm=args.arm)
        )
    except (
        ValueError,
        RunAborted,
        AlpacaPaperConfigurationError,
        AlpacaPaperEndpointError,
    ) as exc:
        print(json.dumps({"error": type(exc).__name__, "detail": str(exc)}))
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    return 1 if report["errors"] else 0


if __name__ == "__main__":
    sys.exit(main())
