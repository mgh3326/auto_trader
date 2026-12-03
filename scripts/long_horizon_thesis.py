#!/usr/bin/env python3
"""장기 보유 논지 등록, 조회 및 월간 검토."""

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter, ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.long_horizon_thesis import (  # noqa: E402
    STRATEGY_ID,
    ThesisInput,
    append_thesis,
    latest_theses,
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    write = commands.add_parser("set", help="논지 등록 미리보기 또는 추가")
    for flag in ("account-ref", "market", "symbol", "thesis", "recorded-by"):
        write.add_argument(f"--{flag}", required=True)
    for direction in ("below", "above"):
        write.add_argument(f"--invalidate-at-or-{direction}", type=Decimal)
    write.add_argument("--non-price-invalidation")
    write.add_argument("--non-price-invalidated", action="store_true")
    write.add_argument("--next-review-date", type=date.fromisoformat, required=True)
    write.add_argument("--commit", action="store_true")
    write.add_argument("--database-url-env", help="운영자 DB URL 환경 변수 이름")
    listing = commands.add_parser("list", help="현재 논지 조회")
    report = commands.add_parser("report", help="월말 기준 손익 및 귀속 보고서")
    for command in (listing, report):
        command.add_argument("--account-ref")
        command.add_argument("--market")
    report.add_argument("--month", required=True, help="검토 월 YYYY-MM")
    report.add_argument(
        "--fill-coverage", type=Path, help="계좌·기간별 체결 커버리지 증거 JSON"
    )
    return parser.parse_args(argv)


async def run(
    args: argparse.Namespace,
    session_factory: Callable[[], Any] | None = None,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    now = now or datetime.now(UTC)
    out: dict[str, Any] = {"strategy_id": STRATEGY_ID}
    thesis = ThesisInput.model_validate(vars(args)) if args.command == "set" else None
    if thesis is not None and not args.commit:
        return {**out, "persisted": False, "thesis": thesis.model_dump(mode="json")}
    coverage = []
    if args.command == "report":
        from app.services.long_horizon_thesis_report import FillCoverage

        coverage = (
            TypeAdapter(list[FillCoverage]).validate_json(
                args.fill_coverage.read_text()
            )
            if args.fill_coverage is not None
            else []
        )
    if thesis is not None and session_factory is None:
        url = os.environ.get(args.database_url_env or "")
        if not url:
            raise ValueError("operator_database_url_required")
        engine = create_async_engine(url)
        try:
            return await run(args, async_sessionmaker(engine), now=now)
        finally:
            await engine.dispose()
    if session_factory is None:
        from app.core.db import AsyncSessionLocal

        session_factory = AsyncSessionLocal
    async with session_factory() as db:
        if thesis is not None:
            async with db.begin():
                saved = await append_thesis(db, thesis)
            return {**out, "persisted": True, "thesis": saved.model_dump(mode="json")}
        account_refs = None if args.account_ref is None else {args.account_ref}
        if args.command == "list":
            rows = await latest_theses(
                db, now, market=args.market, account_refs=account_refs
            )
            return {**out, "theses": [row.model_dump(mode="json") for row in rows]}

        from app.services.long_horizon_thesis_report import monthly_report

        return {
            **out,
            **await monthly_report(
                db,
                args.month,
                now,
                market=args.market,
                account_refs=account_refs,
                coverage=coverage,
            ),
        }


def main() -> int:
    try:
        result = asyncio.run(run(parse_args()))
    except ValidationError as exc:
        print(
            json.dumps(
                {"error": "invalid_thesis", "fields": [e["loc"] for e in exc.errors()]}
            )
        )
        return 2
    except (ValueError, ArithmeticError, OSError, SQLAlchemyError) as exc:
        print(json.dumps({"error": type(exc).__name__}))
        return 2
    print(json.dumps(result, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
