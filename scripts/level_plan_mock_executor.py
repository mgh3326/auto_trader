"""hk 8211 level-plan mock executor CLI (manual, no scheduler registration).

One invocation is one pass (``--once``): read the latest level-plan batch of the
venue (``binance_spot_demo`` -> ``binance``, ``alpaca_paper`` -> ``us``,
``kis_mock`` -> the ``kr`` batch of the mock account), reconcile the mock journal
with the venue, and act on each plan. ``--dry-run``
(default) reads plans, journal and quotes and prints decisions; it writes
nothing and sends nothing. ``--confirm`` additionally needs
``LEVEL_PLAN_MOCK_EXECUTOR_ENABLED="true"`` and the venue's existing gates
(Binance spot demo, or ``MOCK_STRATEGY_US_ENABLED`` plus
``ALPACA_PAPER_AUTOMATED_SUBMIT_ENABLED`` with the exact paper URL and expected
account suffixes, or the KIS mock config). Every gate refuses before any DB or
network access. The KIS mock venue only trades the KRX regular session: passes
are skipped outside it (``--loop`` keeps running for the next session).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import sys
import time
from datetime import datetime
from datetime import time as day_time

from app.services.brokers.alpaca.exceptions import (
    AlpacaPaperConfigurationError,
    AlpacaPaperEndpointError,
)
from app.services.level_plan_mock_executor.adapter import build_binance_spot_adapter
from app.services.level_plan_mock_executor.alpaca_adapter import (
    ET,
    build_alpaca_paper_adapter,
)
from app.services.level_plan_mock_executor.constants import (
    ARMS,
    ARMS_NOT_APPLICABLE,
    FULL_SCORE,
    GATE_ENV,
    MOCK_VENUES,
    PRICE_ONLY,
    VENUE_ALPACA_PAPER,
    VENUE_BINANCE_SPOT_DEMO,
    VENUE_KIS_MOCK,
    assert_limits_locked,
    require_executor_enabled,
)
from app.services.level_plan_mock_executor.kis_adapter import (
    KST,
    build_kis_mock_adapter,
    krx_session,
)
from app.services.level_plan_mock_executor.runner import (
    Executor,
    RunAborted,
    read_binance_plans,
    read_kis_mock_plans,
    read_us_plans,
    run_paired,
)
from app.services.mock_strategy.recorder import MockStrategyRecorder

VENUES = MOCK_VENUES
ALPACA_START = day_time(4, 0)
ALPACA_END = day_time(20, 0)


async def run(
    *,
    confirm: bool,
    venue: str = VENUE_BINANCE_SPOT_DEMO,
    arm: str | None = None,
    manage_only: bool = False,
) -> dict:
    require_executor_enabled()
    assert_limits_locked()
    arm = FULL_SCORE if arm is None else arm
    if arm not in (*ARMS, "both"):
        raise ValueError("unsupported arm")
    if venue == VENUE_ALPACA_PAPER:
        adapter = await build_alpaca_paper_adapter(
            confirm=confirm, read_only=not confirm
        )
        read_plans = read_us_plans
    elif venue == VENUE_KIS_MOCK:
        adapter = await build_kis_mock_adapter(confirm=confirm, read_only=not confirm)
        read_plans = read_kis_mock_plans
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

        def executor(selected: str | None) -> Executor:
            return Executor(
                adapter=adapter,
                recorder=recorder,
                read_plans=read_plans,
                confirm=confirm,
                dry_run=not confirm,
                arm=selected,
                manage_only=manage_only,
            )

        if venue == VENUE_BINANCE_SPOT_DEMO:
            return {"arm_status": ARMS_NOT_APPLICABLE, **await executor(None).run()}
        if arm != "both":
            return await executor(arm).run()
        return await run_paired(executor(FULL_SCORE), executor(PRICE_ONLY))
    finally:
        await adapter.aclose()


def _alpaca_is_open(now: datetime | None = None) -> bool:
    current = (now or datetime.now(ET)).astimezone(ET).time()
    return ALPACA_START <= current < ALPACA_END


def _krx_is_open(now: datetime | None = None) -> bool:
    """KRX regular session only; the venue never trades outside it."""
    try:
        return krx_session(now or datetime.now(KST)) is not None
    except ValueError:
        return False


async def _wait_for_next_boundary(stop: asyncio.Event, interval: int) -> bool:
    """Wait for the next wall-clock interval boundary, or a stop signal."""
    delay = interval - (time.time() % interval)
    try:
        await asyncio.wait_for(stop.wait(), timeout=delay)
    except TimeoutError:
        return False
    return True


async def run_loop(
    *,
    confirm: bool,
    venue: str,
    arm: str,
    interval: int,
    stop: asyncio.Event,
) -> int:
    iteration = 0
    while not stop.is_set():
        # The top-level gate is intentionally re-read before every pass. `run`
        # checks it again at its existing pre-DB boundary.
        if os.environ.get(GATE_ENV) != "true":
            return 0
        iteration += 1
        # Alpaca paper has no pass at all outside its tradable window; the KIS
        # mock venue keeps a manage-only pass (reconcile + expiry/supersede
        # cancels, no new order) so a plan expiring tonight is settled today.
        if venue != VENUE_ALPACA_PAPER or _alpaca_is_open():
            try:
                report = await run(
                    confirm=confirm,
                    venue=venue,
                    arm=arm,
                    manage_only=venue == VENUE_KIS_MOCK and not _krx_is_open(),
                )
                print(json.dumps(report, indent=2, sort_keys=True))
            except RunAborted:
                raise
            except Exception as exc:
                # A transient DB/connection failure should not end a service.
                print(
                    json.dumps({"error": type(exc).__name__, "iteration": iteration}),
                    file=sys.stderr,
                )
        if await _wait_for_next_boundary(stop, interval):
            return 0
    return 0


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
        "--once",
        action="store_true",
        help="한 번 실행 (스케줄러 사본 호환)",
    )
    parser.add_argument(
        "--loop",
        action="store_true",
        help="실행기 게이트가 꺼지거나 SIGTERM을 받을 때까지 반복 실행",
    )
    parser.add_argument(
        "--interval",
        type=int,
        default=60,
        help="반복 간격(초, 기본값: 60)",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--confirm", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.loop and args.interval < 1:
        print(json.dumps({"error": "interval은 1 이상이어야 합니다"}))
        return 2
    if args.loop:
        stop = asyncio.Event()

        def request_stop(_signum: int, _frame: object) -> None:
            stop.set()

        previous_handler = signal.signal(signal.SIGTERM, request_stop)
        try:
            return asyncio.run(
                run_loop(
                    confirm=args.confirm,
                    venue=args.venue,
                    arm=args.arm,
                    interval=args.interval,
                    stop=stop,
                )
            )
        except RunAborted as exc:
            print(json.dumps({"error": type(exc).__name__, "detail": str(exc)}))
            return 2
        finally:
            signal.signal(signal.SIGTERM, previous_handler)
    try:
        report = asyncio.run(run(confirm=args.confirm, venue=args.venue, arm=args.arm))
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
