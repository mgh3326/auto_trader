#!/usr/bin/env python3
"""Plan or append strategy registry entries below stage live (hk 7454, hk 8223).

Writes go through ``append_strategy_event`` on the at_app non-live function.
Dry-run is the default and never opens a database connection; ``--commit``
writes. The CLI has no stage option and never produces stage ``live``.

``register`` validates a strategy identity and budget and prints the plan. It
does not write yet: ``strategy_stage_events`` has no backtest_pending stage and
no budget column (design decision pending; see
docs/runbooks/strategy-registry.md).
"""

import argparse
import asyncio
import json
import os
import re
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Literal, get_args

from pydantic import BaseModel, Field, model_validator
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.strategy_registry import (  # noqa: E402
    Market,
    StrategyBudget,
    StrategyEvent,
    StrategyMetrics,
    append_strategy_event,
    backtest_passed,
)

STRATEGY_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.-]*$"
CODE_SHA_PATTERN = r"^([0-9a-f]{40}|[0-9a-f]{64})$"
HK_KEY_PATTERN = r"^[a-z][a-z0-9-]*/[A-Za-z0-9][A-Za-z0-9._/-]*$"
EVIDENCE_SOURCES = ("tradingview", "at_replay")
BUDGET_CURRENCIES = ("KRW", "USDT")
# This CLI's own bound on one strategy's budget. It is not the watchlist
# total, which has no cap (hk 8499).
STRATEGY_BUDGET_MAX_KRW = Decimal("3000000")
BACKTEST_KEYS = frozenset(
    {
        "trades",
        "profit_factor",
        "net_after_costs",
        "groups_passed",
        "groups_total",
        "source",
    }
)
MOCK_KEYS = frozenset({"round_trips", "net_after_costs"})
OPTIONAL_METRIC_KEYS = frozenset({"budget"})
REGISTER_REFUSAL = (
    "register --commit은 아무 행도 쓰지 않습니다(persisted=false): "
    "strategy_stage_events에 backtest_pending 단계와 budget 열이 없습니다(결정 A: CLI만, 스키마 변경 없음). "
    "미리보기 plan만 출력합니다."
)


class Refused(ValueError):
    """A refusal that still prints a payload (exit 2) showing what was and was not written."""

    def __init__(self, message: str, payload: dict):
        super().__init__(message)
        self.payload = {
            "preview": True,
            "persisted": False,
            "refused": message,
            **payload,
        }


def positive_decimal(value: str) -> Decimal:
    try:
        number = Decimal(value)
    except InvalidOperation:
        raise argparse.ArgumentTypeError("expected a positive decimal") from None
    if not number.is_finite() or number <= 0:
        raise argparse.ArgumentTypeError("expected a positive decimal")
    return number


class RegistrationPlan(BaseModel):
    strategy_id: str = Field(pattern=STRATEGY_ID_PATTERN, max_length=128)
    code_sha: str = Field(pattern=CODE_SHA_PATTERN)
    markets: list[Market] = Field(min_length=1, max_length=4)
    price_inputs: list[str]
    non_price_inputs: list[str]
    budget: Decimal = Field(gt=0)
    budget_currency: Literal["KRW", "USDT"]

    @model_validator(mode="after")
    def check_markets_and_budget(self):
        if len(set(self.markets)) != len(self.markets):
            raise ValueError("markets must be unique")
        if self.budget_currency == "KRW" and self.budget > STRATEGY_BUDGET_MAX_KRW:
            raise ValueError(f"budget exceeds {STRATEGY_BUDGET_MAX_KRW} KRW")
        return self


def evidence_key(raw: str) -> str:
    if not re.fullmatch(HK_KEY_PATTERN, raw):
        raise ValueError(
            "evidence must be an hk document key such as evidence/<date>/<name>"
        )
    return raw


def _reject_json_constant(name: str):
    raise ValueError(f"JSON constant {name} is not allowed")


def load_metrics(raw: str, keys: frozenset[str]) -> dict:
    try:
        data = json.loads(raw, parse_constant=_reject_json_constant)
    except ValueError:
        raise ValueError("--metrics must be a JSON object") from None
    if not isinstance(data, dict):
        raise ValueError("--metrics must be a JSON object")
    unknown = sorted(set(data) - keys - OPTIONAL_METRIC_KEYS)
    missing = sorted(keys - set(data))
    if unknown:
        raise ValueError(f"unknown metrics keys: {unknown}")
    if missing:
        raise ValueError(f"missing metrics keys: {missing}")
    return data


def json_decimal(data: dict, key: str) -> Decimal:
    raw = data[key]
    if not isinstance(raw, str):
        raise ValueError(f"{key} must be a decimal string")
    try:
        value = Decimal(raw)
    except InvalidOperation:
        raise ValueError(f"{key} must be a decimal string") from None
    if not value.is_finite():
        raise ValueError(f"{key} must be finite")
    return value


def json_count(data: dict, key: str) -> int:
    raw = data[key]
    if type(raw) is not int or raw < 0:
        raise ValueError(f"{key} must be a non-negative integer")
    return raw


def json_budget(data: dict) -> StrategyBudget | None:
    if "budget" not in data:
        return None
    raw = data["budget"]
    if not isinstance(raw, dict) or set(raw) != {"currency", "amount"}:
        raise ValueError("budget must be an object with exactly currency and amount")
    return StrategyBudget(currency=raw["currency"], amount=json_decimal(raw, "amount"))


def backtest_metrics(data: dict) -> StrategyMetrics:
    trades = json_count(data, "trades")
    groups_total = json_count(data, "groups_total")
    groups_passed = json_count(data, "groups_passed")
    if groups_total < 1 or groups_passed > groups_total:
        raise ValueError(
            "groups_passed must be within 0..groups_total with groups_total >= 1"
        )
    if data["source"] not in EVIDENCE_SOURCES:
        raise ValueError(f"source must be one of {list(EVIDENCE_SOURCES)}")
    return StrategyMetrics(
        profit_factor_after_cost=json_decimal(data, "profit_factor"),
        trades=trades,
        backtest_bundles=groups_total,
        passed_backtest_bundles=groups_passed,
        net_after_costs=json_decimal(data, "net_after_costs"),
        evidence_source=data["source"],
        budget=json_budget(data),
    )


def mock_metrics(data: dict) -> StrategyMetrics:
    round_trips = json_count(data, "round_trips")
    if round_trips < 1:
        raise ValueError("round_trips must be at least 1")
    net = json_decimal(data, "net_after_costs")
    return StrategyMetrics(
        trades=round_trips,
        mock_round_trip_succeeded=True,
        net_after_costs=net,
        expectancy_after_cost=net / round_trips,
        budget=json_budget(data),
    )


def identity_fields(args: argparse.Namespace) -> dict:
    return {
        "strategy_id": args.strategy_id,
        "code_sha": args.code_sha,
        "markets": list(args.market),
        "price_inputs": list(args.price_input or []),
        "non_price_inputs": list(args.non_price_input or []),
    }


def backtest_event(args: argparse.Namespace) -> StrategyEvent:
    metrics = backtest_metrics(load_metrics(args.metrics, BACKTEST_KEYS))
    if not backtest_passed(metrics):
        raise Refused(
            "백테스트가 레지스트리 규칙(PF 1.2 이상, 거래 100 이상, 묶음 절반 이상 통과)을 "
            "통과하지 못했습니다. 단계를 기록하지 않습니다. 근거는 hk 문서에 남깁니다.",
            {"metrics": metrics.model_dump(mode="json")},
        )
    return StrategyEvent(
        stage="backtest_passed",
        evidence_refs=[evidence_key(args.evidence)],
        metrics=metrics,
        **identity_fields(args),
    )


def mock_event(args: argparse.Namespace) -> StrategyEvent:
    metrics = mock_metrics(load_metrics(args.metrics, MOCK_KEYS))
    return StrategyEvent(
        stage="mock_running",
        evidence_refs=[evidence_key(args.evidence)],
        metrics=metrics,
        **identity_fields(args),
    )


def refuse_live(event: StrategyEvent) -> None:
    if event.stage == "live":
        raise ValueError("stage live는 이 CLI가 쓰지 않습니다(운영자 승격 전용)")


def register_plan(args: argparse.Namespace) -> RegistrationPlan:
    return RegistrationPlan(
        **identity_fields(args),
        budget=args.budget,
        budget_currency=args.budget_currency,
    )


def database_url(env_name: str):
    try:
        url = make_url(os.environ[env_name])
        if (
            url.drivername not in ("postgresql", "postgresql+asyncpg")
            or not url.database
        ):
            raise ValueError
    except (KeyError, ValueError, SQLAlchemyError):
        raise ValueError(f"{env_name} must hold a PostgreSQL URL") from None
    return url.set(drivername="postgresql+asyncpg")


async def run(args: argparse.Namespace) -> dict:
    if args.command == "register":
        plan = register_plan(args)
        if args.commit:
            raise Refused(REGISTER_REFUSAL, {"plan": plan.model_dump(mode="json")})
        return {
            "preview": True,
            "persisted": False,
            "plan": plan.model_dump(mode="json"),
        }

    event = (
        backtest_event(args) if args.command == "record-backtest" else mock_event(args)
    )
    refuse_live(event)
    if not args.commit:
        return {
            "preview": True,
            "persisted": False,
            "event": event.model_dump(mode="json"),
        }

    engine = create_async_engine(
        database_url(args.database_url_env), isolation_level="READ COMMITTED"
    )
    try:
        async with AsyncSession(engine) as db, db.begin():
            version = await append_strategy_event(db, event)
    finally:
        await engine.dispose()
    return {
        "preview": False,
        "persisted": True,
        "version": version,
        "event": event.model_dump(mode="json"),
    }


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__)
    root.add_argument("--database-url-env", default="DATABASE_URL")
    commands = root.add_subparsers(dest="command", required=True)
    for name in ("register", "record-backtest", "record-mock"):
        args = commands.add_parser(name)
        args.add_argument("--strategy-id", required=True)
        args.add_argument("--code-sha", required=True, help="40 or 64 lowercase hex")
        args.add_argument(
            "--market", action="append", choices=get_args(Market), required=True
        )
        args.add_argument("--price-input", action="append", default=None)
        args.add_argument("--non-price-input", action="append", default=None)
        args.add_argument("--commit", action="store_true")
        if name == "register":
            args.add_argument("--budget", type=positive_decimal, required=True)
            args.add_argument(
                "--budget-currency", choices=BUDGET_CURRENCIES, default="KRW"
            )
        else:
            args.add_argument("--evidence", required=True, help="hk document key")
            args.add_argument(
                "--metrics",
                required=True,
                help="JSON object; decimal values are JSON strings",
            )
    return root


def main() -> int:
    cli = parser()
    try:
        result = asyncio.run(run(cli.parse_args()))
    except Refused as exc:
        print(json.dumps(exc.payload, ensure_ascii=False, default=str))
        return 2
    except ValueError as exc:
        cli.exit(2, f"{exc}\n")
    except (SQLAlchemyError, OSError) as exc:
        cli.exit(
            1, f"strategy registry database operation failed ({type(exc).__name__})\n"
        )
    print(json.dumps(result, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
