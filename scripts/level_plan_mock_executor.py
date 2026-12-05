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

``--entry-ab`` (hk 8466, Alpaca paper only) replaces the ranking arms with the two
entry styles ``recovery_cross`` and ``bar_retest`` for SPY and QQQ; each takes
its recovery line from ``--recovery-line SYMBOL=PRICE`` (default: the plan's
``buy_max_price``). Signals count only from data read after the first pass of a
session; with ``--loop`` the interval must stay below the 150 s restart gap.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import signal
import sys
import time
from collections.abc import Mapping, Sequence
from datetime import datetime
from datetime import time as day_time
from decimal import Decimal, InvalidOperation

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
    ENTRY_AB_SYMBOLS,
    ENTRY_STYLES,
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
from app.services.level_plan_mock_executor.entry_ab import MAX_WATCH_GAP
from app.services.level_plan_mock_executor.entry_ab_runner import (
    EntryStyleBook,
    run_entry_ab,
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
ENTRY_AB_VENUE_REQUIRED = "entry A/B runs on alpaca_paper only"


def parse_recovery_lines(values: Sequence[str]) -> dict[str, Decimal]:
    """``SYMBOL=PRICE`` inputs; symbols are the entry A/B set, each at most once."""
    lines: dict[str, Decimal] = {}
    for value in values:
        symbol, separator, price_text = value.partition("=")
        if not separator or symbol not in ENTRY_AB_SYMBOLS or symbol in lines:
            raise ValueError(
                f"--recovery-line SYMBOL=PRICE, once per symbol of {ENTRY_AB_SYMBOLS}"
            )
        try:
            price = Decimal(price_text)
        except InvalidOperation:
            raise ValueError(
                f"recovery line price of {symbol} is not a number"
            ) from None
        if not price.is_finite() or price <= 0:
            raise ValueError(f"recovery line price of {symbol} must be positive")
        lines[symbol] = price
    return lines


async def run(
    *,
    confirm: bool,
    venue: str = VENUE_BINANCE_SPOT_DEMO,
    arm: str | None = None,
    manage_only: bool = False,
    entry_ab: bool = False,
    recovery_lines: Mapping[str, Decimal] | None = None,
) -> dict:
    require_executor_enabled()
    assert_limits_locked()
    arm = FULL_SCORE if arm is None else arm
    if arm not in (*ARMS, "both"):
        raise ValueError("unsupported arm")
    if entry_ab and venue != VENUE_ALPACA_PAPER:
        raise ValueError(ENTRY_AB_VENUE_REQUIRED)
    if recovery_lines and not entry_ab:
        raise ValueError("recovery lines belong to the entry A/B mode")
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

        if entry_ab:
            books = [
                EntryStyleBook(
                    style=style,
                    adapter=adapter,
                    recorder=recorder,
                    read_plans=read_plans,
                    confirm=confirm,
                    dry_run=not confirm,
                )
                for style in ENTRY_STYLES
            ]
            return await run_entry_ab(books, lines=recovery_lines or {})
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
    entry_ab: bool = False,
    recovery_lines: Mapping[str, Decimal] | None = None,
) -> int:
    entry_options = (
        {"entry_ab": True, "recovery_lines": recovery_lines} if entry_ab else {}
    )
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
                    **entry_options,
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
    experiment = parser.add_mutually_exclusive_group()
    experiment.add_argument(
        "--arm",
        choices=(*ARMS, "both"),
        default="both",
        help="comparison arm (default: both)",
    )
    experiment.add_argument(
        "--entry-ab",
        action="store_true",
        help="SPY·QQQ 진입 방식 A/B 비교 실행 (alpaca_paper 전용)",
    )
    parser.add_argument(
        "--recovery-line",
        action="append",
        default=[],
        metavar="SYMBOL=PRICE",
        help="--entry-ab 의 회복선 (기본값: 플랜 buy_max_price)",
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
    try:
        recovery_lines = parse_recovery_lines(args.recovery_line)
        if recovery_lines and not args.entry_ab:
            raise ValueError("--recovery-line은 --entry-ab와 함께만 씁니다")
        if args.entry_ab and args.venue != VENUE_ALPACA_PAPER:
            raise ValueError(ENTRY_AB_VENUE_REQUIRED)
        gap = int(MAX_WATCH_GAP.total_seconds())
        if args.entry_ab and args.loop and args.interval >= gap:
            raise ValueError(f"--entry-ab의 interval은 {gap}초 미만이어야 합니다")
    except ValueError as exc:
        print(json.dumps({"error": type(exc).__name__, "detail": str(exc)}))
        return 2
    entry_options = (
        {"entry_ab": True, "recovery_lines": recovery_lines} if args.entry_ab else {}
    )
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
                    **entry_options,
                )
            )
        except RunAborted as exc:
            print(json.dumps({"error": type(exc).__name__, "detail": str(exc)}))
            return 2
        finally:
            signal.signal(signal.SIGTERM, previous_handler)
    try:
        report = asyncio.run(
            run(confirm=args.confirm, venue=args.venue, arm=args.arm, **entry_options)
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
