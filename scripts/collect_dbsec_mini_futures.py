"""Manually collect DB Securities mini KOSPI200 futures observations."""

from __future__ import annotations

import argparse
import asyncio
from contextlib import aclosing

from app.services.brokers.dbsec.market_data import (
    DBSECClient,
    DBSECConfig,
    DBSECError,
    validate_symbol,
)


async def _collect(args: argparse.Namespace) -> int:
    from app.core.config import settings
    from app.services.brokers.dbsec.recorder import append_observation

    config = DBSECConfig.from_settings(settings)
    config.check()

    from app.core.db import AsyncSessionLocal

    count = 0
    async with (
        DBSECClient(config) as client,
        AsyncSessionLocal() as db,
    ):
        if args.session == "day":
            await append_observation(db, await client.day_quote(args.symbol))
            await db.commit()
            return 1

        async with aclosing(client.night_stream(args.symbol)) as stream:
            deadline = asyncio.get_running_loop().time() + args.seconds
            while asyncio.get_running_loop().time() < deadline:
                try:
                    async with asyncio.timeout_at(deadline):
                        observation = await anext(stream)
                except (StopAsyncIteration, TimeoutError):
                    break
                await append_observation(db, observation)
                await db.commit()
                count += 1
    if count == 0:
        raise DBSECError("DB Securities night stream yielded zero observations")
    return count


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--session", choices=("day", "night"), required=True)
    parser.add_argument(
        "--symbol",
        required=True,
        help="DB Securities mini contract code for this session",
    )
    parser.add_argument(
        "--seconds", type=int, default=30, help="Night capture duration"
    )
    parser.add_argument(
        "--commit", action="store_true", help="Fetch and append observations"
    )
    args = parser.parse_args()
    try:
        validate_symbol(args.symbol)
        if args.seconds <= 0:
            raise DBSECError("--seconds must be positive")
        if args.commit:
            count = asyncio.run(_collect(args))
            print(f"DB Securities {args.session} observations appended: {count}")
        else:
            print(
                f"DRY RUN DB Securities {args.session} symbol={args.symbol} seconds={args.seconds}"
            )
    except DBSECError as exc:
        parser.exit(1, f"{exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
