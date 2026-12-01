"""Print level-plan outcomes and rank aggregates as JSON."""

import argparse
import asyncio
from datetime import date
from typing import get_args
from uuid import UUID

from sqlalchemy.exc import TimeoutError as PoolTimeoutError

from app.services.level_plans.outcomes import (
    MAX_COHORT_PLANS,
    OutcomeCohortTooLarge,
    OutcomeMarket,
    read_outcomes,
)


async def _run(args: argparse.Namespace) -> None:
    from app.core.db import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        report = await read_outcomes(
            db,
            args.market,
            start_date=args.start_date,
            end_date=args.end_date,
            run_id=args.run_id,
            limit=MAX_COHORT_PLANS,
        )
    print(report.model_dump_json(indent=2))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--market", required=True, choices=get_args(OutcomeMarket))
    parser.add_argument("--from", dest="start_date", type=date.fromisoformat)
    parser.add_argument("--to", dest="end_date", type=date.fromisoformat)
    parser.add_argument("--run-id", type=UUID)
    args = parser.parse_args()
    if (
        args.start_date is not None
        and args.end_date is not None
        and args.start_date > args.end_date
    ):
        parser.error("--from must be on or before --to")
    from app.services.retro_v1.envelope import RetroReadError

    try:
        asyncio.run(_run(args))
    except OutcomeCohortTooLarge as exc:
        parser.exit(2, f"{exc}\n")
    except (RetroReadError, PoolTimeoutError):
        parser.exit(1, "Level-plan outcome storage unavailable\n")


if __name__ == "__main__":
    main()
