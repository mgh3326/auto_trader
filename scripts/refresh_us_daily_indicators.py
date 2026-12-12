"""Materialize indicators for the latest settled XNYS session only."""

from __future__ import annotations

import argparse
import asyncio
from datetime import UTC, datetime


def latest_session(now: datetime):
    from app.services.daily_indicators import settled_sessions

    sessions = settled_sessions("us", 1, now=now)
    return sessions[-1] if sessions else None


async def run() -> dict[str, object]:
    from app.core.db import AsyncSessionLocal
    from app.services.daily_indicators import build_daily_indicators

    now = datetime.now(UTC)
    session = latest_session(now)
    if session is None:
        return {"status": "no_settled_session"}
    async with AsyncSessionLocal() as db:
        inserted = await build_daily_indicators(
            db, "us", session, now=now, max_rows_per_statement=100
        )
        await db.commit()
    return {"status": "ok", "session": session.isoformat(), "inserted": inserted}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    print(asyncio.run(run()))


if __name__ == "__main__":
    main()
