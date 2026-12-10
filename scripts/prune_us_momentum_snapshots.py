"""Thin old US intraday mover snapshot rows (hk 8655).

Preview by default; ``--commit`` deletes one trading day per transaction. For US
``trading_date`` values older than ``--keep-days`` (default 7, never below 7) only
the rows the movers readers need survive (see
``app/services/invest_momentum_events/retention.py``). KR rows are never read.

Output is counts per day; no symbol or payload is printed. Not scheduled by this
repository. The design session runs it on the pi after the ``raw_payload``
migration, then reclaims the space (VACUUM FULL or pg_repack).

    uv run python -m scripts.prune_us_momentum_snapshots --database-url-env DATABASE_URL
    uv run python -m scripts.prune_us_momentum_snapshots --database-url-env DATABASE_URL --commit

Exit codes: 0 finished, 1 input or database error.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import os
import re
import sys
from collections.abc import Sequence
from zoneinfo import ZoneInfo

from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.services.invest_momentum_events import retention

_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class InputError(Exception):
    pass


def _database_url(env_name: str) -> str:
    """Resolve the named URL to an asyncpg DSN; errors never echo it."""
    if not _ENV_NAME.fullmatch(env_name):
        raise InputError("--database-url-env must be an environment variable name")
    raw = os.environ.get(env_name)
    if raw is None or not raw.strip():
        raise InputError(f"environment variable {env_name} is not set or empty")
    try:
        url = make_url(raw.strip())
    except Exception:
        raise InputError(f"{env_name} does not hold a PostgreSQL URL") from None
    if url.drivername not in ("postgresql", "postgresql+asyncpg") or not url.database:
        raise InputError(f"{env_name} does not hold a PostgreSQL URL")
    return url.set(drivername="postgresql+asyncpg").render_as_string(
        hide_password=False
    )


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--database-url-env", required=True, metavar="NAME")
    parser.add_argument(
        "--keep-days",
        type=int,
        default=retention.MIN_KEEP_DAYS,
        help=f"US days newer than this are untouched (minimum {retention.MIN_KEEP_DAYS})",
    )
    parser.add_argument(
        "--commit", action="store_true", help="delete (default: preview)"
    )
    return parser


async def _main_async(args: argparse.Namespace) -> int:
    try:
        today = dt.datetime.now(ZoneInfo("America/New_York")).date()
        cutoff = retention.retention_cutoff(today, args.keep_days)
        url = _database_url(args.database_url_env)
    except (InputError, ValueError) as exc:
        print(json.dumps({"status": "input_error", "error": str(exc)}), file=sys.stderr)
        return 1
    engine = create_async_engine(url, pool_pre_ping=True)
    try:
        report = await retention.run_retention(
            async_sessionmaker(engine, expire_on_commit=False),
            cutoff=cutoff,
            commit=args.commit,
        )
    except Exception as exc:  # database or invariant failure; never echo the URL
        print(
            json.dumps({"status": "error", "error_class": type(exc).__name__}),
            file=sys.stderr,
        )
        return 1
    finally:
        await engine.dispose()
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    return asyncio.run(_main_async(_parser().parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
