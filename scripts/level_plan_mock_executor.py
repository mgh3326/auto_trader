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
from typing import Literal

from app.services.brokers.alpaca.exceptions import (
    AlpacaPaperConfigurationError,
    AlpacaPaperEndpointError,
)
from app.services.level_plan_mock_executor.adapter import build_binance_spot_adapter
from app.services.level_plan_mock_executor.alpaca_adapter import (
    build_alpaca_paper_adapter,
)
from app.services.level_plan_mock_executor.constants import (
    ARMS,
    ARMS_NOT_APPLICABLE,
    FULL_SCORE,
    MOCK_VENUES,
    ORDER_STYLES,
    PRICE_ONLY,
    VENUE_ALPACA_PAPER,
    VENUE_BINANCE_SPOT_DEMO,
    OrderStyle,
    assert_limits_locked,
    require_executor_enabled,
)
from app.services.level_plan_mock_executor.runner import (
    Executor,
    RunAborted,
    read_binance_plans,
    read_us_plans,
    run_paired,
    run_styles,
)
from app.services.mock_strategy.recorder import MockStrategyRecorder

VENUES = MOCK_VENUES


async def run(
    *,
    confirm: bool,
    venue: str = VENUE_BINANCE_SPOT_DEMO,
    arm: str | None = None,
    order_style: OrderStyle | Literal["both"] = "passive",
) -> dict:
    require_executor_enabled()
    assert_limits_locked()
    arm = FULL_SCORE if arm is None else arm
    if arm not in (*ARMS, "both"):
        raise ValueError("unsupported arm")
    if order_style not in (*ORDER_STYLES, "both"):
        raise ValueError("unsupported order style")
    if venue != VENUE_ALPACA_PAPER and order_style != "passive":
        raise ValueError("order style requires Alpaca paper")
    if venue == VENUE_ALPACA_PAPER:
        adapter = await build_alpaca_paper_adapter(
            confirm=confirm, read_only=not confirm
        )
        read_plans = read_us_plans
    elif venue == VENUE_BINANCE_SPOT_DEMO:
        if arm == PRICE_ONLY:
            raise ValueError(ARMS_NOT_APPLICABLE)
        adapter = await build_binance_spot_adapter(
            confirm=confirm, read_only=not confirm
        )
        read_plans = read_binance_plans
    else:
        raise ValueError(f"unsupported venue {venue!r}")
    try:
        recorder = MockStrategyRecorder()

        def executor(selected: str | None, style: OrderStyle | None = None) -> Executor:
            return Executor(
                adapter=adapter,
                recorder=recorder,
                read_plans=read_plans,
                confirm=confirm,
                dry_run=not confirm,
                arm=selected,
                order_style=style,
            )

        if venue == VENUE_BINANCE_SPOT_DEMO:
            return {"arm_status": ARMS_NOT_APPLICABLE, **await executor(None).run()}
        if order_style == "both":
            arms = ARMS if arm == "both" else (arm,)
            return await run_styles(
                [executor(label, style) for style in ORDER_STYLES for label in arms]
            )
        if arm != "both":
            return await executor(arm, order_style).run()
        return await run_paired(
            executor(FULL_SCORE, order_style), executor(PRICE_ONLY, order_style)
        )
    finally:
        await adapter.aclose()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--venue", required=True, choices=list(VENUES))
    parser.add_argument(
        "--arm",
        choices=(*ARMS, "both"),
        default="both",
        help="comparison arm (default: both)",
    )
    parser.add_argument(
        "--order-style",
        choices=(*ORDER_STYLES, "both"),
        default="passive",
        help="Alpaca paper entry style (default: passive)",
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
            run(
                confirm=args.confirm,
                venue=args.venue,
                arm=args.arm,
                order_style=args.order_style,
            )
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
