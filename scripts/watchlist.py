#!/usr/bin/env python3
"""Preview or append operator watchlist revisions."""

import argparse
import asyncio
import json
import os
import sys
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import get_args

from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.strategy_registry import (  # noqa: E402
    Market,
    Side,
    WatchEntry,
    change_watchlist,
    require_operator,
    watchlist_rows,
    watchlist_symbol,
)


def positive_decimal(value: str) -> Decimal:
    try:
        number = Decimal(value)
    except InvalidOperation:
        raise argparse.ArgumentTypeError("expected a positive decimal") from None
    if not number.is_finite() or number <= 0:
        raise argparse.ArgumentTypeError("expected a positive decimal")
    return number


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__)
    root.add_argument("--database-url-env", default="DATABASE_URL")
    commands = root.add_subparsers(dest="command", required=True)
    for command in ("add", "remove", "list", "history"):
        args = commands.add_parser(command)
        args.add_argument("market", choices=get_args(Market))
        if command == "history":
            args.add_argument("symbol", nargs="?")
        if command in ("add", "remove"):
            args.add_argument("symbol")
            args.add_argument("--actor", required=True)
            args.add_argument("--reason", required=True)
            args.add_argument("--commit", action="store_true")
        if command == "add":
            args.add_argument("--budget-krw", type=positive_decimal)
            args.add_argument("--allowed-side", choices=get_args(Side), default="both")
            args.add_argument("--max-buy-price", type=positive_decimal)
            args.add_argument("--min-sell-price", type=positive_decimal)
            args.add_argument(
                "--one-share-price-krw",
                type=positive_decimal,
                help="Recent one-share quote in KRW, converted to KRW for US equities",
            )
    return root


async def run(args: argparse.Namespace) -> dict:
    entry = None
    if args.command in ("add", "remove"):
        require_operator(args.actor)
    if args.command == "add":
        if (
            args.commit
            and args.market in ("kr", "us_day")
            and args.one_share_price_krw is None
        ):
            raise ValueError(
                "equity commits require --one-share-price-krw for the budget check"
            )
        fields = {
            "allowed_side": args.allowed_side,
            "max_buy_price": args.max_buy_price,
            "min_sell_price": args.min_sell_price,
        }
        if args.budget_krw is not None:
            fields["budget_krw"] = args.budget_krw
        entry = WatchEntry.model_validate(fields)
    env_name = args.database_url_env
    try:
        url = make_url(os.environ[env_name])
        if (
            url.drivername not in ("postgresql", "postgresql+asyncpg")
            or not url.database
        ):
            raise ValueError
    except (KeyError, ValueError, SQLAlchemyError):
        raise ValueError(f"{env_name} must hold a PostgreSQL URL") from None
    engine = create_async_engine(
        url.set(drivername="postgresql+asyncpg"), isolation_level="READ COMMITTED"
    )
    try:
        async with AsyncSession(engine) as db, db.begin():
            if args.command in ("add", "remove"):
                result = await change_watchlist(
                    db,
                    args.market,
                    args.symbol,
                    entry,
                    actor=args.actor,
                    reason=args.reason,
                    commit=args.commit,
                )
                if entry is not None and args.market in ("kr", "us_day"):
                    quote = args.one_share_price_krw
                    if quote is None:
                        result["warning"] = (
                            "One-share affordability unchecked. Supply --one-share-price-krw."
                        )
                    elif quote > entry.budget_krw:
                        result["warning"] = "One share exceeds the symbol budget."
                return result
            symbol = getattr(args, "symbol", None)
            return {
                "market": args.market,
                "rows": await watchlist_rows(
                    db,
                    args.market,
                    history=args.command == "history",
                    symbol=watchlist_symbol(args.market, symbol)
                    if symbol is not None
                    else None,
                ),
            }
    finally:
        await engine.dispose()


def encode(value: object) -> str:
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, datetime):
        return value.isoformat()
    raise TypeError(f"cannot encode {type(value).__name__}")


def main() -> int:
    cli = parser()
    try:
        result = asyncio.run(run(cli.parse_args()))
    except ValueError as exc:
        cli.exit(2, f"{exc}\n")
    except (SQLAlchemyError, OSError) as exc:
        cli.exit(1, f"Watchlist database operation failed ({type(exc).__name__})\n")
    print(json.dumps(result, default=encode, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
