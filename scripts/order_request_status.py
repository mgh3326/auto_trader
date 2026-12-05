"""hk 8493 — read-only status of one board order request.

    uv run python -m scripts.order_request_status --request-id <id>

Prints the stored request, its outcome and the ledger rows of its mock leg as
JSON. Reads inside a READ ONLY transaction; it never writes and never calls a
broker. Exit 0 found, 2 unknown request id, 1 read failure.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from typing import Any

from sqlalchemy import text

from app.core.db import AsyncSessionLocal
from app.services.order_requests import status as request_status


async def read(request_id: str, *, sessions: Any = AsyncSessionLocal) -> dict | None:
    async with sessions() as db:
        await db.execute(text("SET TRANSACTION READ ONLY"))
        await db.execute(text("SET LOCAL statement_timeout = '8s'"))
        try:
            return await request_status.read_status(db, request_id)
        finally:
            await db.rollback()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request-id", required=True)
    args = parser.parse_args(argv)
    try:
        found = asyncio.run(read(args.request_id))
    except Exception as exc:  # noqa: BLE001 - class only: no DSN or row text
        print(json.dumps({"error": "read_failed", "error_class": type(exc).__name__}))
        return 1
    if found is None:
        print(json.dumps({"error": "request_not_found"}))
        return 2
    print(json.dumps(found, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
