"""Why a candidate's order path did not run, and what would let it run (hk 8468).

The path table says which order path could act on a level plan at all. Whether
its switches are on is read from the process that evaluates the report: it is not
a stored history of the executor's settings, and the response labels it so.
Switch names only are reported, never values.
"""

import os
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from app.core.config import settings
from app.services.candidate_outcomes.models import PathBlock
from app.services.candidate_outcomes.rules import Candidate, PlanFact, Verdict
from app.services.kis_live_p2_limits import P2_ENDS, P2_SYMBOLS
from app.services.level_plans.continuity import session_windows
from app.services.level_plans.outcomes import OutcomeMarket

GATEWAY = "EXECUTION_INTENT_GATEWAY_ENABLED"
GATEWAY_ROUTE = "EXECUTION_INTENT_GATEWAY_ROUTE_ENABLED"
GATEWAY_KIS_LIVE = "EXECUTION_INTENT_GATEWAY_KIS_LIVE_ENABLED"
GATEWAY_TOSS_US = "EXECUTION_INTENT_GATEWAY_TOSS_LIVE_US_ENABLED"
KIS_MOCK = "KIS_MOCK_ENABLED"
MOCK_EXECUTOR = "LEVEL_PLAN_MOCK_EXECUTOR_ENABLED"
MOCK_STRATEGY_US = "MOCK_STRATEGY_US_ENABLED"
ALPACA_SUBMIT = "ALPACA_PAPER_AUTOMATED_SUBMIT_ENABLED"
P2_NXT = "KIS_LIVE_P2_NXT_ENABLED"
UPBIT_P1 = "UPBIT_EXECUTION_PILOT_ENABLED"

#: Mirrors of the Upbit P1 runner's closed market list and end date; the runner
#: module itself reaches the broker, so tests pin these against it.
UPBIT_P1_MARKETS = ("KRW-BTC", "KRW-ETH")
UPBIT_P1_END = date(2026, 12, 31)
UNLISTED_RATIONALE = "mock_unlisted_candidate"
STRATEGY_PREFIX = "level_plan."

_ZONES: Mapping[str, str] = {"us": "America/New_York", "upbit": "UTC"}


@dataclass(frozen=True)
class OrderPath:
    name: str
    gates: tuple[str, ...]
    #: Strategy-registry id that must be ``live``, if the path needs one.
    strategy_id: str | None = None


def gate_snapshot() -> dict[str, bool]:
    """Each switch as this process reads it, by the rule its owner uses."""
    env = os.environ
    return {
        GATEWAY: env.get(GATEWAY) == "true",
        GATEWAY_ROUTE: settings.EXECUTION_INTENT_GATEWAY_ROUTE_ENABLED is True,
        GATEWAY_KIS_LIVE: env.get(GATEWAY_KIS_LIVE) == "true",
        GATEWAY_TOSS_US: env.get(GATEWAY_TOSS_US) == "true",
        KIS_MOCK: settings.kis_mock_enabled is True,
        MOCK_EXECUTOR: env.get(MOCK_EXECUTOR) == "true",
        MOCK_STRATEGY_US: settings.mock_strategy_us_enabled is True,
        ALPACA_SUBMIT: settings.alpaca_paper_automated_submit_enabled is True,
        P2_NXT: env.get(P2_NXT) == "true",
        UPBIT_P1: env.get(UPBIT_P1) == "true",
    }


def live_path_exists(market: OutcomeMarket, symbol: str, day: date) -> bool:
    """Whether any live order path can act on a live plan of this symbol."""
    if market in ("kr", "us"):
        return True
    if market == "kr_nxt":
        return symbol in P2_SYMBOLS and day <= P2_ENDS
    if market == "upbit":
        return symbol in UPBIT_P1_MARKETS and day <= UPBIT_P1_END
    return False


def _live_intent_path(name: str, switch: str, plan: PlanFact) -> OrderPath:
    """A live intent path: gateway switches and a ``live`` registry strategy."""
    return OrderPath(
        name,
        (GATEWAY, GATEWAY_ROUTE, switch),
        None if plan.rule_version is None else f"{STRATEGY_PREFIX}{plan.rule_version}",
    )


def order_paths(
    market: OutcomeMarket, plan: PlanFact, day: date
) -> tuple[OrderPath, ...]:
    """The order paths that can act on this plan row; empty when there is none."""
    e1_mock = OrderPath("e1:kis_mock", (GATEWAY, GATEWAY_ROUTE, KIS_MOCK))
    if plan.side == "reduce" and market != "kr":
        return ()
    if market == "kr":
        if plan.account == "kis_mock":
            executor = OrderPath("level_plan_mock:kis_mock", (MOCK_EXECUTOR, KIS_MOCK))
            return (e1_mock,) if plan.side == "reduce" else (executor, e1_mock)
        if plan.mock_only:
            return (e1_mock,)
        return (_live_intent_path("e1:kis_live", GATEWAY_KIS_LIVE, plan),)
    if market == "us":
        if not plan.mock_only:
            # The live Toss intent path buys only (hk 8354, wired by hk 8463).
            return (_live_intent_path("e1:toss_live", GATEWAY_TOSS_US, plan),)
        return (
            OrderPath(
                "level_plan_mock:alpaca_paper",
                (MOCK_EXECUTOR, MOCK_STRATEGY_US, ALPACA_SUBMIT),
            ),
        )
    if plan.mock_only or not live_path_exists(market, plan.symbol, day):
        return ()
    if market == "kr_nxt":
        return (OrderPath("pilot:kis_nxt_p2", (P2_NXT,)),)
    return (OrderPath("pilot:upbit_p1", (UPBIT_P1,)),)


def traded_since(
    market: OutcomeMarket, cutoff_at: datetime, evaluated_at: datetime
) -> bool:
    """Whether the market was open at any point after the plan's cutoff.

    A date the calendar cannot classify counts as open: closure is not claimed
    without proof.
    """
    if market == "upbit":
        return evaluated_at > cutoff_at
    zone = ZoneInfo(_ZONES.get(market, "Asia/Seoul"))
    day = cutoff_at.astimezone(zone).date()
    last = evaluated_at.astimezone(zone).date()
    while day <= last:
        windows = session_windows(market, day)
        if windows is None:
            return True
        if any(
            max(opens, cutoff_at) < min(closes, evaluated_at)
            for opens, closes in windows
        ):
            return True
        day += timedelta(days=1)
    return False


def _missing(
    path: OrderPath, gates: Mapping[str, bool], live: Collection[str] | None
) -> list[str]:
    missing = [name for name in path.gates if not gates.get(name, False)]
    if path.strategy_id is not None and live is not None:
        if path.strategy_id not in live:
            missing.append(f"strategy_registry_not_live:{path.strategy_id}")
    return missing


_NO_PLAN = {
    "no_plan_batch": "level_plan_batch_built",
    "scoring_row_unranked": "scoring_row_ranked",
    "not_selected_for_plan": "symbol_selected_into_plan",
    "plan_built_from_other_row": "symbol_selected_into_plan",
}


def not_run(
    candidate: Candidate,
    verdict: Verdict,
    *,
    evaluated_at: datetime,
    gates: Mapping[str, bool],
    live_strategies: Collection[str] | None,
) -> PathBlock | None:
    """The run block of a candidate with no order sent, else ``None``.

    Nothing is claimed when the order sources could not be read.
    """
    if any(record.sent for record in verdict.chosen):
        return None
    if verdict.reason == "order_evidence_unavailable":
        return None
    plan = verdict.plan
    expired = (
        plan is not None
        and plan.valid_until is not None
        and evaluated_at >= plan.valid_until
    )
    if verdict.outcome == "order_refused":
        return PathBlock(
            reason="order_refused",
            next_condition="new_plan_needed" if expired else "refusal_cleared",
            basis="stored_evidence",
            detail=[item for item in (verdict.evidence.reason,) if item],
        )
    if verdict.reason in _NO_PLAN:
        return PathBlock(
            reason=verdict.reason,
            next_condition=_NO_PLAN[verdict.reason],
            basis="stored_evidence",
        )
    if plan is None:
        return None
    if verdict.outcome == "held":
        return PathBlock(
            reason="hold_decision",
            next_condition="position_exit_decision",
            basis="plan_row",
        )
    if verdict.reason == "plan_watch":
        return PathBlock(
            reason="plan_watch",
            next_condition="plan_row_becomes_active",
            basis="plan_row",
            detail=[item for item in (plan.reason_code,) if item],
        )

    def block(reason, condition, basis, detail=()):
        return PathBlock(
            reason=reason,
            next_condition="new_plan_needed" if expired else condition,
            basis=basis,
            detail=list(detail),
        )

    if not traded_since(candidate.market, plan.batch_cutoff_at, evaluated_at):
        return block("session_closed", "session_opens", "session_calendar")
    day = candidate.session_date
    paths = order_paths(candidate.market, plan, day)
    if not paths:
        if (
            plan.mock_only
            and UNLISTED_RATIONALE in plan.rationale_codes
            and live_path_exists(candidate.market, plan.symbol, day)
        ):
            return block("watchlist_missing", "symbol_added_to_watchlist", "plan_row")
        return block(
            "no_live_path",
            "live_order_path_exists",
            "plan_row",
            ["mock_only_plan"] if plan.mock_only else [],
        )
    missing = [(path, _missing(path, gates, live_strategies)) for path in paths]
    if all(names for _, names in missing):
        return block(
            "gate_off",
            "gates_enabled",
            "evaluator_environment",
            [f"{path.name}:{name}" for path, names in missing for name in names],
        )
    if verdict.touch is not None and verdict.touch.status == "not_touched":
        return block(
            "condition_not_reached", "price_reaches_trigger", "stored_evidence"
        )
    touch_reason = None if verdict.touch is None else verdict.touch.reason
    return block(
        "no_order_recorded",
        "order_path_runs_in_session",
        "stored_evidence",
        [touch_reason] if touch_reason else [],
    )
