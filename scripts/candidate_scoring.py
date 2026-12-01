"""Build, list, and evaluate stored candidate rankings."""

import argparse
import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

from app.services.candidate_scoring.policy import DEFAULT_CONFIG, MARKETS, load_policy
from app.services.candidate_scoring.runs import (
    append_run,
    read_run,
    run_context,
    top_candidates,
)


async def _run(args: argparse.Namespace) -> dict:
    from app.core.db import AsyncSessionLocal
    from app.services.candidate_scoring.forward import evaluate_run
    from app.services.candidate_scoring.inputs import load_candidates

    async with AsyncSessionLocal() as db:
        if args.action == "build":
            cutoff = args.cutoff or datetime.now(UTC)
            universe, coverage, factor_sources = await load_candidates(
                db, args.market, cutoff
            )
            policy = load_policy(args.config)
            from app.services.candidate_scoring.early_rules import (
                INTRADAY_FACTORS,
                PAIR_MINUTES,
            )

            if any(
                INTRADAY_FACTORS.intersection(rules)
                for rules in policy.factors.values()
            ):
                from app.services.candidate_scoring.early_detection import (
                    with_intraday_features,
                )
                from app.services.candidate_scoring.early_store import (
                    session_bounds,
                    session_date,
                )

                bounds = session_bounds(args.market, session_date(args.market, cutoff))
                if bounds is not None and bounds[0] <= cutoff < bounds[1]:
                    universe, _ = await with_intraday_features(
                        db,
                        args.market,
                        cutoff,
                        *bounds,
                        universe,
                        PAIR_MINUTES,
                    )
            run_id = await append_run(
                db, args.market, cutoff, universe, policy, coverage, factor_sources
            )
            await db.commit()
            return {
                "run_id": str(run_id),
                "market": args.market,
                **run_context(args.market, cutoff),
                "as_of": cutoff.isoformat(),
                "cutoff_at": cutoff.isoformat(),
            }
        run = await read_run(db, args.market, args.run_id)
        if run is None:
            raise SystemExit("Candidate scoring run not found")
        if args.action == "evaluate":
            return await evaluate_run(
                db, args.market, run, args.as_of or datetime.now(UTC)
            )
        return top_candidates(run, args.limit)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)
    build = actions.add_parser("build")
    build.add_argument("--cutoff", type=datetime.fromisoformat)
    build.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    listing = actions.add_parser("list")
    listing.add_argument(
        "--limit", type=int, choices=range(1, 101), default=10, metavar="1..100"
    )
    evaluate = actions.add_parser("evaluate")
    evaluate.add_argument("--as-of", type=datetime.fromisoformat)
    for action in (build, listing, evaluate):
        action.add_argument("--market", choices=MARKETS, required=True)
    for action in (listing, evaluate):
        action.add_argument("--run-id", type=UUID, required=action is evaluate)
    print(
        json.dumps(asyncio.run(_run(parser.parse_args())), ensure_ascii=False, indent=2)
    )


if __name__ == "__main__":
    main()
