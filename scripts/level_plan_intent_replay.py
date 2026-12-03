"""Dry replay of level plan triggers through the E1 gateway (hk 8004).

In memory only: no database, no broker, no environment change. It runs the real
level plan issuer and the real intent gateway over a plan table, a journal and a
ledger that live in the process, and prints what a delivery sequence would do:
which intent each trigger resolves to, the journal key it sends under, whether
the gateway sent or replayed, and how many orders would have reached the broker.

    uv run python -m scripts.level_plan_intent_replay \\
        --plans contracts/level-plans/v2/examples/active_kr.yaml \\
        --account-ref acct_0123456789abcdef0123456789abcdef \\
        --now 2026-12-02T01:00:00+00:00 [--events events.yaml] [--expect-sends 1]

``--plans`` is a ``level-plans/v2`` read API response. Without ``--events`` the
replay is: a trigger delivered twice, a reconnect replay, then a newer version of
the symbol and a trigger for the old one. ``--events`` is a YAML/JSON list of
``{do: trigger|trigger_batch|reconnect|restate|publish|settle|cash, ...}`` steps (see
``app/services/execution_intent_gateway/level_plan_replay.py``).

A ``reduce`` plan (hk 8063) is replayed the same way. A ``trigger`` event for it names
``delivery`` (``pre_submit`` or ``trigger``) and ``leg`` (``target`` or ``stop``); a
triggered leg carries the ``quote`` that fired it (``best_bid``, ``bid_depth``), and
``position``/``sellable`` default to the plan's own ``held`` record. A ``settle`` event
may name a ``leg``. Without ``--events`` a reduce plan is replayed as: the resting
take-profit delivered twice and after a reconnect (one order), then the same version
delivered the other way (refused). ``--expect-sends 1`` holds for that default.

``--cash-krw`` is the mock account's orderable cash (default 100,000,000): plans that
trigger together are funded from it in scoring-rank order, an earlier intent holds
its notional until the ledger finishes its order, and the first plan that does not
fit is ``not_funded`` along with everything behind it.

Exit codes: 0 done, 1 ``--expect-sends`` was not met, 2 the input is unusable.
The issuer's session calendar is replaced by "every day closes at 15:30 KST"
unless ``--real-calendar`` is given.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from app.services.execution_intent_gateway.level_plan_replay import (
    DEFAULT_CASH_KRW,
    ReplayInputError,
    default_events,
    replay,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--plans", required=True, type=Path)
    parser.add_argument("--events", type=Path)
    parser.add_argument("--account-ref", required=True)
    parser.add_argument(
        "--now",
        required=True,
        help="ISO 8601 instant with an offset: the replay never reads the clock",
    )
    parser.add_argument("--expect-sends", type=int)
    parser.add_argument("--real-calendar", action="store_true")
    parser.add_argument(
        "--cash-krw",
        type=int,
        default=DEFAULT_CASH_KRW,
        help="the account's orderable cash (whole KRW, >= 0)",
    )
    return parser


def _load(path: Path) -> Any:
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ReplayInputError(f"cannot read {path}: {exc}") from exc


def _now(text: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ReplayInputError(f"--now is not an ISO 8601 instant: {text}") from exc
    if parsed.tzinfo is None:
        raise ReplayInputError("--now needs a UTC offset")
    return parsed.astimezone(UTC)


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.cash_krw < 0:
            raise ReplayInputError("--cash-krw must be >= 0")
        response = _load(args.plans)
        if not isinstance(response, dict):
            raise ReplayInputError("--plans is not a level-plans/v2 response")
        events = default_events(response) if args.events is None else _load(args.events)
        if not isinstance(events, list):
            raise ReplayInputError("--events is not a list")
        report = asyncio.run(
            replay(
                response,
                events,
                account_ref=args.account_ref,
                now=_now(args.now),
                use_real_calendar=args.real_calendar,
                cash_krw=args.cash_krw,
            )
        )
    except ReplayInputError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    if args.expect_sends is not None:
        placed = report["sends"].get("place", 0)
        if placed != args.expect_sends:
            print(
                f"expected {args.expect_sends} order(s) to be sent, {placed} would be",
                file=sys.stderr,
            )
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
