"""Manually collect DB Securities mini KOSPI200 futures observations."""

from __future__ import annotations

import argparse
import asyncio
import os
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing

from app.services.brokers.dbsec.market_data import (
    DBSECClient,
    DBSECConfig,
    DBSECError,
    Observation,
    validate_symbol,
)

_NIGHT_BUFFER_CAPACITY = 1024


async def _capture_night(
    stream: AsyncGenerator[Observation],
    seconds: float,
    write: Callable[[Observation], Awaitable[None]],
) -> int:
    # Reserve one extra slot so the receiver can always signal completion.
    pending: asyncio.Queue[Observation | None] = asyncio.Queue(
        _NIGHT_BUFFER_CAPACITY + 1
    )

    async def receive() -> None:
        clock = asyncio.get_running_loop().time
        deadline = clock() + seconds
        timeout = asyncio.timeout_at(deadline)
        try:
            async with aclosing(stream), timeout:
                async for observation in stream:
                    if clock() >= deadline:
                        return
                    if pending.qsize() >= _NIGHT_BUFFER_CAPACITY:
                        await asyncio.sleep(0)
                        if clock() >= deadline:
                            return
                        if pending.qsize() >= _NIGHT_BUFFER_CAPACITY:
                            raise DBSECError(
                                "DB Securities night capture incomplete: buffer overflow"
                            )
                    pending.put_nowait(observation)
            raise DBSECError(
                "DB Securities night stream closed before capture deadline"
            )
        except TimeoutError:
            if not timeout.expired():
                raise
        finally:
            pending.put_nowait(None)

    receiver = asyncio.create_task(receive())
    count = 0
    try:
        while (observation := await pending.get()) is not None:
            await write(observation)
            count += 1
        await receiver
    finally:
        if not receiver.done():
            receiver.cancel()
        await asyncio.gather(receiver, return_exceptions=True)
    if count == 0:
        raise DBSECError("DB Securities night stream yielded zero observations")
    return count


async def _collect(args: argparse.Namespace) -> int:
    from app.core.config import settings
    from app.services.brokers.dbsec.recorder import append_observation

    config = DBSECConfig.from_settings(settings)
    config.check()

    from app.core.db import AsyncSessionLocal

    async with DBSECClient(config) as client, AsyncSessionLocal() as db:

        async def write(observation: Observation) -> None:
            await append_observation(db, observation)
            await db.commit()

        if args.session == "day":
            await write(await client.day_quote(args.symbol))
            return 1
        return await _capture_night(
            client.night_stream(args.symbol), args.seconds, write
        )


def main_from_dagu() -> int:
    """Read the DAG's literal parameter values from the container environment."""
    args = [
        "--session",
        os.environ["DBSEC_CAPTURE_SESSION"],
        "--symbol",
        os.environ["DBSEC_CAPTURE_SYMBOL"],
        "--seconds",
        os.environ["DBSEC_CAPTURE_DURATION"],
    ]
    if os.environ["DBSEC_CAPTURE_COMMIT"] == "true":
        args.append("--commit")
    return main(args)


def main(argv: list[str] | None = None) -> int:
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
    args = parser.parse_args(argv)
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
