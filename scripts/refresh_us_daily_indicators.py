"""Materialize indicators for the latest settled XNYS session only."""

from __future__ import annotations

import argparse
import asyncio
import logging
from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

from app.services.market_events.session_calendar import (
    regular_session_bounds,
    trading_session_status,
)
from scripts.backfill_daily_indicators import (
    DEFAULT_BATCH_SIZE,
    DEFAULT_MAX_ROWS,
    DEFAULT_PAUSE_SECONDS,
    batches,
    pause_between_batches,
    session_symbols,
)

logger = logging.getLogger(__name__)
SKIPPED_BY_FLAG = (
    "DAILY_INDICATORS_REFRESH_ENABLED=false 설정으로 일봉 지표 갱신을 건너뜁니다."
)


def latest_session(now: datetime):
    from app.services.daily_indicators import settled_sessions

    sessions = settled_sessions("us", 1, now=now)
    return sessions[-1] if sessions else None


def outside_regular_sessions(now: datetime) -> bool:
    for market, zone in (
        ("kr", ZoneInfo("Asia/Seoul")),
        ("us", ZoneInfo("America/New_York")),
    ):
        day = now.astimezone(zone).date()
        if trading_session_status(market, day) == "unknown":
            return False
        bounds = regular_session_bounds(market, day)
        if bounds is not None and bounds[0] <= now < bounds[1]:
            return False
    return True


async def refresh_session(db, session: date, now: datetime) -> dict[str, object]:
    from app.services.daily_indicators import build_daily_indicators

    symbols = await session_symbols(db, "us", session, None)
    await db.rollback()
    if not symbols:
        return {"status": "no_session_symbols", "session": session.isoformat()}

    inserted = 0
    groups = list(batches(symbols, DEFAULT_BATCH_SIZE))
    for index, group in enumerate(groups):
        if not outside_regular_sessions(datetime.now(UTC)):
            return {
                "status": "regular_session_open",
                "session": session.isoformat(),
                "symbols": len(symbols),
                "batches": len(groups),
                "inserted": inserted,
            }
        inserted += await build_daily_indicators(
            db,
            "us",
            session,
            symbols=group,
            now=now,
            max_rows_per_statement=DEFAULT_MAX_ROWS,
        )
        await db.commit()
        await pause_between_batches(index, len(groups), DEFAULT_PAUSE_SECONDS)
    return {
        "status": "ok",
        "session": session.isoformat(),
        "symbols": len(symbols),
        "batches": len(groups),
        "inserted": inserted,
    }


async def run() -> dict[str, object]:
    from app.core.config import settings

    if not settings.daily_indicators_refresh_enabled:
        logger.info(SKIPPED_BY_FLAG)
        return {"status": "skipped_by_flag"}

    from app.core.db import AsyncSessionLocal

    now = datetime.now(UTC)
    if not outside_regular_sessions(now):
        return {"status": "regular_session_open"}
    session = latest_session(now)
    if session is None:
        return {"status": "no_settled_session"}
    async with AsyncSessionLocal() as db:
        return await refresh_session(db, session, now)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    result = asyncio.run(run())
    print(result)
    if result["status"] not in {"ok", "no_settled_session", "skipped_by_flag"}:
        raise SystemExit(3)


if __name__ == "__main__":
    main()
