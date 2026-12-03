#!/usr/bin/env python3
"""장기 보유 논지 등록 및 조회."""

import argparse
import asyncio
import json
import sys
from collections.abc import Callable
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.long_horizon_thesis import (  # noqa: E402
    STRATEGY_ID,
    ThesisFilters,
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
    listing = commands.add_parser("list", help="현재 논지 조회")
    listing.add_argument("--account-ref")
    listing.add_argument("--market")
    return parser.parse_args(argv)


async def run(
    args: argparse.Namespace,
    session_factory: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {"strategy_id": STRATEGY_ID}
    thesis = ThesisInput.model_validate(vars(args)) if args.command == "set" else None
    if thesis is not None and not args.commit:
        return {**out, "persisted": False, "thesis": thesis.model_dump(mode="json")}
    filters = ThesisFilters.model_validate(vars(args)) if thesis is None else None
    if session_factory is None:
        from app.core.db import AsyncSessionLocal

        session_factory = AsyncSessionLocal
    async with session_factory() as db:
        if thesis is not None:
            async with db.begin():
                saved = await append_thesis(db, thesis)
            return {**out, "persisted": True, "thesis": saved.model_dump(mode="json")}
        assert filters is not None
        account_refs = None if filters.account_ref is None else {filters.account_ref}
        rows = await latest_theses(db, market=filters.market, account_refs=account_refs)
        return {**out, "theses": [row.model_dump(mode="json") for row in rows]}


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
    except (ValueError, ArithmeticError, SQLAlchemyError) as exc:
        print(json.dumps({"error": type(exc).__name__}))
        return 2
    print(json.dumps(result, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
