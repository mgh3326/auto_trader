#!/usr/bin/env python3
"""Build level plans (hk 7464). Dry-run by default; ``--commit`` stores them.

``python -m scripts.build_level_plans --dry-run`` reads the database (and, for
the ``binance`` market, public Binance daily klines) and prints the plans it
would store. ``--commit`` runs the same build and stores one append-only batch
per market. ``--from-scoring-run`` names a stored candidate-scoring run
(``latest`` by default) and takes the candidates from its boards; when no
recent run exists the market fails and stores nothing (hk 9129). ``--account
kis_mock`` (hk 8051) builds the KIS mock account's plan set instead: its held
positions come from the mock balance (else the in-effect mock ledger rows), every
row is a mock row bound to the scoring run, and live output is unchanged without
the flag. It never sends an order, never writes a ledger, and registers no schedule.

Exit 0 = every requested market built, 1 = at least one market failed,
2 = refused (bad arguments).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

from app.services.level_plans import mock_account as mock_rules
from app.services.level_plans import producer, readers, scoring, store
from app.services.level_plans.vocabulary import MARKETS, THESIS_STATES

logger = logging.getLogger(__name__)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build level plans (dry-run by default)."
    )
    parser.add_argument(
        "--markets",
        default=None,
        help=f"Comma-separated markets (default: {','.join(MARKETS)}; "
        "kr with --account kis_mock).",
    )
    parser.add_argument(
        "--account",
        choices=[mock_rules.ACCOUNT],
        default=None,
        help="Build the plan set of one mock account instead of the live one: its "
        "held positions are read from that account (the KIS mock balance, else the "
        "in-effect kis_mock ledger rows) and every row is a mock row bound to the "
        "scoring run. Needs --from-scoring-run and market kr. Live output is "
        "unchanged without this flag.",
    )
    parser.add_argument(
        "--top-n",
        type=int,
        default=None,
        help="Candidates per market (1..200; default LEVEL_PLANS_TOP_N or 20).",
    )
    parser.add_argument(
        "--symbols",
        default="",
        help="Comma-separated symbols to include first (also the Binance universe).",
    )
    parser.add_argument(
        "--from-scoring-run",
        nargs="?",
        const="latest",
        default=None,
        metavar="latest|RUN_ID",
        help="Take candidates from a candidate-scoring run (value defaults to "
        "latest: the newest run of the mapped market within 6 hours). Without "
        "a usable run the market fails and stores no batch (hk 9129).",
    )
    parser.add_argument(
        "--long-term-thesis",
        action="append",
        default=[],
        metavar="SYMBOL=STATE",
        help="Declare a held symbol long-term with its thesis state (intact, "
        "weakened, broken or unreviewed); repeatable. No thesis store exists, so "
        "without a declaration every held position is judged short-horizon. An "
        "intact or unreviewed long-term thesis makes the row a hold.",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Build and print only.")
    mode.add_argument("--commit", action="store_true", help="Store the batches.")
    return parser.parse_args(argv)


def _theses(values: list[str]) -> dict[str, str]:
    """``SYMBOL=STATE`` declarations; a repeated symbol or a state outside the closed
    vocabulary is an error, never a guess."""
    theses: dict[str, str] = {}
    for value in values:
        symbol, _, state = value.partition("=")
        symbol, state = symbol.strip(), state.strip()
        if not symbol or state not in THESIS_STATES or symbol in theses:
            raise ValueError(f"invalid --long-term-thesis {value!r}")
        theses[symbol] = state
    return theses


def _markets(value: str | None) -> list[str]:
    requested = [part.strip() for part in (value or "").split(",") if part.strip()]
    unknown = [market for market in requested if market not in MARKETS]
    if unknown:
        raise ValueError(f"unknown market(s): {','.join(unknown)}")
    return requested or list(MARKETS)


def _plan_payload(batch: producer.MarketPlans) -> dict[str, Any]:
    def dec(value: Any) -> str | None:
        return None if value is None else str(value)

    return {
        "market": batch.market,
        "session_date": batch.session_date.isoformat(),
        "cutoff_at": batch.cutoff_at.isoformat(),
        "observed_at": batch.observed_at.isoformat(),
        "rules_version": batch.rules_version,
        "watchlist_state": batch.watchlist_state,
        "warnings": list(batch.warnings),
        "params": batch.params,
        "plans": [
            {
                "symbol": plan.symbol,
                "side": "buy" if plan.v2 is None else plan.v2.side,
                "state": plan.state,
                "reason_code": plan.reason_code,
                "rationale_codes": list(plan.rationale_codes),
                "quote_currency": plan.quote_currency,
                "buy_limit_price": dec(plan.buy_limit_price),
                "buy_max_price": dec(plan.buy_max_price),
                "quantity": dec(plan.quantity),
                "notional": dec(plan.notional),
                "sell_target_price": dec(plan.sell_target_price),
                "stop_price": dec(plan.stop_price),
                "invalidation_price": dec(plan.invalidation_price),
                "valid_until": None
                if plan.valid_until is None
                else plan.valid_until.isoformat(),
                "budget": dec(plan.budget),
                "budget_source": plan.budget_source,
                "mock_only": plan.mock_only,
            }
            for plan in batch.plans
        ],
    }


def _failed_symbols(batch: producer.MarketPlans) -> set[str]:
    failures = batch.params.get("plan_computation_failures")
    if not isinstance(failures, dict):
        return set()
    symbols = failures.get("symbols")
    if not isinstance(symbols, list):
        return set()
    return {symbol for symbol in symbols if isinstance(symbol, str)}


def _failure_majority(batch: producer.MarketPlans) -> bool:
    """Do not publish a batch when rule failures affect a majority of symbols."""
    return bool(batch.plans) and len(_failed_symbols(batch)) * 2 > len(batch.plans)


async def _read_mock_account(
    session_factory: Callable[[], Any], now: datetime
) -> mock_rules.MockAccount:
    from app.services.kis_mock_level_plan_holdings import read_kis_mock_holdings

    async with session_factory() as db:
        return await read_kis_mock_holdings(db, now=now)


async def run(
    args: argparse.Namespace,
    *,
    session_factory: Callable[[], Any],
    now: datetime | None = None,
    top_n: int = 20,
    mock_account_reader: Callable[..., Any] | None = None,
    require_scoring_run: bool = False,
) -> tuple[int, dict[str, Any]]:
    account = getattr(args, "account", None)
    markets = _markets(args.markets)
    if account is not None:
        if getattr(args, "from_scoring_run", None) is None:
            return 2, {"status": "refused", "reason": "account_requires_scoring_run"}
        if getattr(args, "markets", None) is None:
            markets = sorted(mock_rules.SUPPORTED_MARKETS)
        elif not set(markets) <= mock_rules.SUPPORTED_MARKETS:
            return 2, {"status": "refused", "reason": "account_market_unsupported"}
    limit = args.top_n if args.top_n is not None else top_n
    if not 1 <= limit <= 200:
        return 2, {"status": "refused", "reason": "invalid_top_n"}
    try:
        theses = _theses(list(getattr(args, "long_term_thesis", None) or []))
    except ValueError:
        return 2, {"status": "refused", "reason": "invalid_long_term_thesis"}
    selection = getattr(args, "from_scoring_run", None)
    if selection is not None and selection != "latest":
        try:
            UUID(selection)
        except ValueError:
            return 2, {"status": "refused", "reason": "invalid_scoring_run_id"}
    configured = tuple(part.strip() for part in args.symbols.split(",") if part.strip())
    observed = (now or datetime.now(UTC)).astimezone(UTC)

    batches: list[producer.MarketPlans] = []
    failures: dict[str, str] = {}
    runs: dict[str, str] = {}
    skipped: dict[str, str] = {}
    fallbacks: dict[str, str] = {}
    for market in markets:
        run: scoring.ScoringRun | None = None
        if selection is not None:
            try:
                async with session_factory() as db:
                    resolution = await scoring.resolve(db, market, selection, observed)
            except Exception as exc:  # noqa: BLE001 - one market, never hidden
                logger.warning(
                    "level plans scoring lookup %s failed: %s",
                    market,
                    type(exc).__name__,
                )
                failures[market] = type(exc).__name__
                continue
            if resolution.status == "skipped":
                skipped[market] = resolution.reason or ""
                continue
            if resolution.status == "fallback":
                if require_scoring_run:
                    failures[market] = resolution.reason or "no_scoring_run"
                    continue
                fallbacks[market] = resolution.reason or ""
            else:
                run = resolution.run
                if run is None:
                    failures[market] = "scoring_run_unresolved"
                    continue
                # hk 9129: an explicit id must resolve to itself.
                if selection != "latest" and str(UUID(run.run_id)) != str(
                    UUID(selection)
                ):
                    failures[market] = "scoring_run_id_mismatch"
                    continue
                runs[market] = run.run_id
        mock_account: mock_rules.MockAccount | None = None
        if account is not None:
            if run is None:
                # The run could not be used (no recent run, wrong market): a mock
                # build has no screener fallback, so it builds nothing.
                skipped[market] = fallbacks.pop(market, "no_scoring_run")
                continue
            try:
                mock_account = await (mock_account_reader or _read_mock_account)(
                    session_factory, observed
                )
            except Exception as exc:  # noqa: BLE001 - one market, never hidden
                logger.warning(
                    "level plans mock account read %s failed: %s",
                    market,
                    type(exc).__name__,
                )
                failures[market] = type(exc).__name__
                continue
        try:
            async with session_factory() as db:
                batch = await producer.build_market(
                    db,
                    market,
                    top_n=limit,
                    now=observed,
                    configured_symbols=configured,
                    scoring_run=run,
                    long_term_theses=theses,
                    mock_account=mock_account,
                )
            batches.append(batch)
            if batch.publication_block_reason is not None:
                failures[market] = batch.publication_block_reason
            elif _failed_symbols(batch):
                failures[market] = "plan_computation_failed"
        except readers.CalendarUnavailable as exc:
            failures[market] = f"calendar_unavailable:{exc}"
        except Exception as exc:  # noqa: BLE001 - one market must not hide others
            logger.warning(
                "level plans market %s failed: %s", market, type(exc).__name__
            )
            failures[market] = type(exc).__name__

    report: dict[str, Any] = {
        "status": "built",
        "observed_at": observed.isoformat(),
        "top_n": limit,
        "markets": {batch.market: _plan_payload(batch) for batch in batches},
        "failures": failures,
    }
    if account is not None:
        report["account"] = account
    if selection is not None:
        report["from_scoring_run"] = {
            "selection": selection,
            "runs": runs,
            "skipped": skipped,
            "fallback": fallbacks,
        }

    if args.commit:
        stored: dict[str, int] = {}
        not_stored: dict[str, str] = {}
        for batch in batches:
            if batch.publication_block_reason is not None:
                not_stored[batch.market] = batch.publication_block_reason
                continue
            if _failure_majority(batch):
                not_stored[batch.market] = "plan_computation_failure_majority"
                continue
            async with session_factory() as db, db.begin():
                stored[batch.market] = await store.insert_batch(db, batch)
        report["stored_batches"] = stored
        if not_stored:
            report["not_stored_batches"] = not_stored
        report["status"] = "stored" if not failures else "stored_with_failures"
    return (1 if failures else 0), report


async def _main(args: argparse.Namespace) -> int:
    try:
        from app.core.config import settings
        from app.core.db import AsyncSessionLocal

        code, report = await run(
            args,
            session_factory=AsyncSessionLocal,
            top_n=settings.LEVEL_PLANS_TOP_N,
            # hk 9129: a scoring-based build never falls back to the screener;
            # without a usable run the market fails and stores no batch.
            require_scoring_run=args.from_scoring_run is not None,
        )
    except ValueError as exc:
        print(json.dumps({"status": "refused", "reason": str(exc)}, sort_keys=True))
        return 2
    except Exception as exc:  # noqa: BLE001 - class name only, never a driver message
        logger.error("level plan build failed: %s", type(exc).__name__)
        return 1
    print(json.dumps(report, ensure_ascii=False, sort_keys=True, default=str))
    return code


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(list(argv) if argv is not None else None)
    from app.core.cli import setup_logging_and_sentry

    setup_logging_and_sentry(service_name="build_level_plans")
    return asyncio.run(_main(args))


if __name__ == "__main__":
    raise SystemExit(main())
