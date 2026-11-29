"""Manual Upbit watch-vs-executable candidate snapshot (hk 7356).

Dry run (default) reads stored bars and events plus one public orderbook GET and
prints the snapshot; nothing is written. ``--commit`` also stores it append-only.
No order is placed and no scheduler is registered.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from app.services.upbit_exec_candidates import contracts


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Upbit 원화 후보의 관찰/실행 가능 스냅샷을 출력합니다(주문 없음)."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="출력만 합니다(기본값).")
    mode.add_argument(
        "--commit", action="store_true", help="스냅샷을 추가 전용으로 저장합니다."
    )
    parser.add_argument("--limit", type=int, default=contracts.DEFAULT_LIMIT)
    args = parser.parse_args(argv)
    if not 1 <= args.limit <= contracts.MAX_LIMIT:
        parser.error(f"--limit must be between 1 and {contracts.MAX_LIMIT}")
    args.dry_run = not args.commit
    return args


async def _run(args: argparse.Namespace) -> dict[str, object]:
    from app.core.db import AsyncSessionLocal
    from app.services.upbit_exec_candidates import service

    async with AsyncSessionLocal() as session:
        built = await service.build_snapshot(session, limit=args.limit)
        if args.dry_run:
            await session.rollback()
            return {"mode": "dry_run", "snapshot_id": None, **built.as_dict()}
        snapshot_id = await service.persist(session, built, origin="cli")
    return {"mode": "commit", "snapshot_id": snapshot_id, **built.as_dict()}


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    report = asyncio.run(_run(args))
    json.dump(report, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
