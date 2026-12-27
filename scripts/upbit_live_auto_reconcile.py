"""Scheduleless Upbit live reconciliation; preview unless explicitly applied."""

import argparse
import asyncio
import json

from app.core.config import settings
from app.mcp_server.tooling.live_order_ledger import live_reconcile_orders_impl
from scripts.kis_us_auto_reconcile import _clean, _failure_conditions


async def _run(*, apply: bool) -> int:
    result = await live_reconcile_orders_impl(
        market="crypto",
        broker="upbit",
        dry_run=not apply,
        scope="full",
    )
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))
    conditions = _failure_conditions(result)
    if conditions:
        print(f"실패: 대사 실행이 완료되지 않았다 (조건: {', '.join(conditions)})")
        return 4
    if not all(_clean(row, apply=apply) for row in result.get("reconciled", [])):
        print("주의: 대사 결과를 확인해야 합니다")
        return 3
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Upbit 실계좌 주문 대사")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if args.apply and settings.UPBIT_LIVE_AUTO_RECONCILE_ENABLED is not True:
        print("--apply 실행에는 UPBIT_LIVE_AUTO_RECONCILE_ENABLED 스위치가 필요합니다")
        return 2
    return asyncio.run(_run(apply=args.apply))


if __name__ == "__main__":
    raise SystemExit(main())
