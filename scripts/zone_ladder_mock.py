"""Binance 현물 데모 오더블록·FVG 사다리 실행기와 전진 결과 보고."""

import argparse
import asyncio
import time
from collections import Counter
from decimal import Decimal
from os import environ

import httpx

from app.services.brokers.binance.spot_demo.zone_ladder import (
    ABORT,
    MarketData,
    Orders,
    require_confirm,
)
from app.services.level_plan_mock_executor.adapter import build_binance_spot_adapter
from app.services.mock_strategy.recorder import MockStrategyRecorder
from app.services.zone_ladder_mock.core import MINUTE
from app.services.zone_ladder_mock.journal import Episode, Journal
from app.services.zone_ladder_mock.runner import Runner

# Published test-window E arm, including unfilled candidates and both directions.
BASELINES = {
    "ob": ("8862", "-0.700", "-0.264"),
    "fvg": ("8916", "-0.1100", "-0.0359"),
}


def report(episodes: list[Episode]) -> None:
    print(
        "팔 | 봉 | 데모 종결/진입 | 데모 평균 순R | 연구 재현 평균 순R | 시험 평균 순R"
    )
    for arm, (task, h1, h4) in BASELINES.items():
        rows = [episode for episode in episodes if episode.zone.arm == arm]
        completed = [e for e in rows if e.net_r is not None]

        def average(values: list[Decimal | None]) -> str:
            numbers = [value for value in values if value is not None]
            return f"{sum(numbers) / len(numbers):.4f}" if numbers else "자료 없음"

        matched = [e for e in completed if e.research_r is not None]
        a = average([e.net_r for e in matched])
        b = average([e.research_r for e in matched])
        print(
            f"{arm} | 1h | {len(completed)}/{sum(bool(e.legs) for e in rows)} | {a} | {b} | {h1} (hk {task})"
        )
        print(f"  데모·연구 비교 표본 {len(matched)}개")
        print(f"{arm} | 4h | 수집 범위 밖 | — | — | {h4} (hk {task})")
        statuses = Counter(e.status for e in rows)
        contact = Counter(state for e in rows for state in e.contact)
        ob_states = Counter(e.ob_state for e in rows if e.ob_state)
        print(f"  진행·제외 {dict(sorted(statuses.items()))}")
        print(f"  봉 접촉 {dict(sorted(contact.items()))}")
        if ob_states:
            print(f"  오더블록 상태 {dict(sorted(ob_states.items()))}")


async def main(args: argparse.Namespace) -> int:
    if args.confirm:
        try:
            require_confirm(True)
        except ValueError as exc:
            print(str(exc))
            return 2
    account_ref = environ.get("BINANCE_SPOT_DEMO_EXPECTED_FINGERPRINT")
    if not account_ref:
        print("BINANCE_SPOT_DEMO_EXPECTED_FINGERPRINT 필요")
        return 2

    from app.core.db import AsyncSessionLocal

    journal = Journal(AsyncSessionLocal)
    if args.report:
        report(await journal.list(account_ref))
        return 0
    adapter = (
        await build_binance_spot_adapter(
            confirm=args.confirm,
            read_only=not args.confirm,
        )
        if args.confirm
        else None
    )
    try:
        orders = Orders(
            adapter.demo if adapter else None,
            MockStrategyRecorder(),
            account_ref=account_ref,
        )
        async with MarketData.open() as client:
            runner = Runner(
                MarketData(client),
                orders,
                journal,
                account_ref=account_ref,
            )
            while True:
                result = await runner.run(
                    int(time.time()),
                    dry_run=not args.confirm,
                    confirm=args.confirm,
                )
                if not args.loop:
                    return 0 if result else 1
                # Run just after the UTC minute boundary so its last bar can close.
                await asyncio.sleep(MINUTE - time.time() % MINUTE + 2)
    finally:
        if adapter is not None:
            await adapter.aclose()


def cli() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    execution = parser.add_mutually_exclusive_group()
    execution.add_argument("--once", action="store_true", help="한 번 실행 (기본값)")
    execution.add_argument("--loop", action="store_true", help="닫힌 분봉마다 실행")
    execution.add_argument(
        "--report", action="store_true", help="데모와 연구 시험 결과 출력"
    )
    writes = parser.add_mutually_exclusive_group()
    writes.add_argument(
        "--dry-run", action="store_true", help="관측과 결정 출력 (기본값)"
    )
    writes.add_argument("--confirm", action="store_true", help="데모 주문 및 취소 확인")
    args = parser.parse_args()
    if args.report and args.confirm:
        parser.error("--report와 --confirm은 함께 사용할 수 없습니다")
    try:
        return asyncio.run(main(args))
    except KeyboardInterrupt:
        return 130
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        print(f"데모 HTTP {status}, 실행 종료")
        return 2 if status in ABORT else 1
    except Exception as exc:
        detail = type(exc).__name__ if isinstance(exc, httpx.HTTPError) else str(exc)
        print(f"실행 종료 ({type(exc).__name__}: {detail})")
        return 1


if __name__ == "__main__":
    raise SystemExit(cli())
