"""Collect Bithumb research observations manually (dry-run by default)."""

import argparse
import asyncio
import json
from collections import Counter
from contextlib import aclosing
from pathlib import Path

from app.services.brokers.bithumb.client import BithumbError, Credentials, Reader
from app.services.brokers.bithumb.collect import collect_private, collect_public
from app.services.brokers.bithumb.observations import append_observations
from app.services.brokers.bithumb.stream import private_observations, raw_output


async def _run(args: argparse.Namespace) -> None:
    credentials = Credentials.from_settings() if args.source != "public" else None
    inserted = 0
    if args.source == "stream":
        assert credentials is not None
        counts: Counter[str] = Counter()
        with raw_output(args.raw_jsonl) as raw:
            async with aclosing(private_observations(credentials, raw)) as stream:
                deadline = asyncio.get_running_loop().time() + args.seconds
                while True:
                    try:
                        async with asyncio.timeout_at(deadline):
                            row = await anext(stream)
                    except TimeoutError:
                        break
                    if args.commit:
                        inserted += await append_observations([row])
                    counts[row.kind] += 1
    else:
        async with Reader(credentials) as reader:
            rows = await (
                collect_public(reader)
                if args.source == "public"
                else collect_private(reader)
            )
        counts = Counter(row.kind for row in rows)
        if args.commit:
            inserted = await append_observations(rows)
    print(
        json.dumps(
            {"dry_run": not args.commit, "observed": counts, "inserted": inserted}
        )
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", choices=("public", "private", "stream"))
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="count observations without writing (default)",
    )
    mode.add_argument(
        "--commit", action="store_true", help="append research observations"
    )
    parser.add_argument(
        "--seconds", type=int, default=60, help="stream capture duration"
    )
    parser.add_argument(
        "--raw-jsonl", type=Path, help="write private stream frames outside the repo"
    )
    args = parser.parse_args()
    if args.seconds <= 0:
        parser.error("--seconds must be positive")
    if args.raw_jsonl and (args.source != "stream" or not args.commit):
        parser.error("--raw-jsonl requires stream --commit")
    try:
        asyncio.run(_run(args))
    except BithumbError as error:
        parser.exit(1, f"{error}\n")
    except Exception:
        parser.exit(1, "Bithumb collection failed\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
