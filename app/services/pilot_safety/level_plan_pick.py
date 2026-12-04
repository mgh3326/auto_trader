"""Read one stored level plan and pick a live pilot's entry symbol from it (hk 8213).

``--level-plan-id`` on a live pilot's ``run-once`` selects the symbol and tags the
claim with the plan's provenance. It does not carry the plan's prices, targets or
stops; the pilot's own pricing, caps, sessions, journal, gates and loss-sell guard
decide everything else. This module only reads: one SELECT against the live plan
set, then pure checks. A refused plan id raises :class:`LevelPlanRefused` with a
closed ``reason`` before any broker or journal write.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import text

from app.services.level_plans.vocabulary import live_batch_predicate

PILOT_SIDE = "buy"

REFUSAL_REASONS = frozenset(
    {
        "plan_id_invalid",
        "plan_not_found",
        "plan_market_mismatch",
        "symbol_outside_pilot_set",
        "plan_not_active",
        "plan_not_buy",
        "plan_not_live",
        "plan_expiry_unknown",
        "plan_expired",
    }
)


class LevelPlanRefused(Exception):
    """A ``--level-plan-id`` the pilot will not act on; ``reason`` is closed."""

    def __init__(self, reason: str) -> None:
        if reason not in REFUSAL_REASONS:
            raise ValueError("unknown level plan refusal reason")
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class LevelPlanPick:
    """The newest live version of the requested plan, reduced to the pilot's facts."""

    requested_id: int
    plan_id: int
    symbol: str
    plan_version: int
    batch_id: int
    scoring_run_id: str | None
    #: hk 8442: the plan's buy limit, for a pilot that adds the plan's own
    #: ``ask_at_or_below`` entry check. P2/P6 do not read it.
    buy_limit_price: Decimal | None = None
    #: hk 8442: the plan's own invalidation and stop levels (same pilot only).
    invalidation_price: Decimal | None = None
    stop_price: Decimal | None = None
    #: hk 8442: the plan's expiry, for a pilot that re-checks it right before
    #: its entry claim and send (the pick itself checks it once, at load).
    valid_until: datetime | None = None

    def claim_tag(self) -> dict[str, Any]:
        """Provenance keys merged into a buy claim payload; sells carry none."""
        return {
            "level_plan_requested_id": self.requested_id,
            "level_plan_id": self.plan_id,
            "level_plan_version": self.plan_version,
            "level_plan_batch_id": self.batch_id,
            "level_plan_scoring_run_id": self.scoring_run_id,
        }

    def report(self) -> dict[str, Any]:
        """Dry-run output: the same provenance, nested under ``level_plan``."""
        return {"level_plan": self.claim_tag()}


# The newest plan for the requested plan's (market, symbol) among live batches.
# The id itself must be live: a mock-account plan id is not found. Versions only
# rise when a plan's execution fields change, so the highest version is current;
# within a version the newest batch wins.
PLAN_ROW_SQL = text(
    f"""
    WITH target AS (
        SELECT p.market, p.symbol
          FROM public.level_plans p
          JOIN public.level_plan_batches b
            ON b.id = p.batch_id AND b.market = p.market
         WHERE p.id = :plan_id AND {live_batch_predicate("b")}
    )
    SELECT p.id, p.market, p.symbol, p.plan_version, p.state, p.side,
           p.mock_only, p.account_type, p.valid_until, p.batch_id,
           p.buy_limit_price, p.invalidation_price, p.stop_price,
           COALESCE(CAST(p.scoring_run_id AS text), p.inputs->>'scoring_run_id')
               AS scoring_run_id,
           b.observed_at
      FROM public.level_plans p
      JOIN public.level_plan_batches b
        ON b.id = p.batch_id AND b.market = p.market
     WHERE p.market = (SELECT market FROM target)
       AND p.symbol = (SELECT symbol FROM target)
       AND {live_batch_predicate("b")}
     ORDER BY p.plan_version DESC, b.observed_at DESC, p.id DESC
     LIMIT 1
    """
)

PlanLoader = Callable[[int], Awaitable[Mapping[str, Any] | None]]


async def load_newest_live_plan(plan_id: int) -> Mapping[str, Any] | None:
    """Default loader: the newest live row for ``plan_id``'s market and symbol."""
    from app.core.db import AsyncSessionLocal

    async with AsyncSessionLocal() as db:
        result = await db.execute(PLAN_ROW_SQL, {"plan_id": plan_id})
        return result.mappings().first()


def check_plan(
    row: Mapping[str, Any] | None,
    *,
    market: str,
    pilot_symbols: Sequence[str],
    now: datetime,
    requested_id: int,
) -> LevelPlanPick:
    """Pure checks on the loaded row, in a fixed order; the first failure wins."""
    if row is None:
        raise LevelPlanRefused("plan_not_found")
    if row["market"] != market:
        raise LevelPlanRefused("plan_market_mismatch")
    if row["symbol"] not in pilot_symbols:
        raise LevelPlanRefused("symbol_outside_pilot_set")
    if row["state"] != "active":
        raise LevelPlanRefused("plan_not_active")
    if row["side"] != PILOT_SIDE:
        raise LevelPlanRefused("plan_not_buy")
    if row["mock_only"] is not False or row["account_type"] not in (None, "live"):
        raise LevelPlanRefused("plan_not_live")
    valid_until = row["valid_until"]
    if valid_until is None:
        raise LevelPlanRefused("plan_expiry_unknown")
    if valid_until <= now:
        raise LevelPlanRefused("plan_expired")
    return LevelPlanPick(
        requested_id=requested_id,
        plan_id=int(row["id"]),
        symbol=str(row["symbol"]),
        plan_version=int(row["plan_version"]),
        batch_id=int(row["batch_id"]),
        scoring_run_id=row["scoring_run_id"],
        buy_limit_price=_limit(row.get("buy_limit_price")),
        invalidation_price=_limit(row.get("invalidation_price")),
        stop_price=_limit(row.get("stop_price")),
        valid_until=valid_until,
    )


def _limit(value: object) -> Decimal | None:
    """The stored buy limit as a finite positive Decimal, else ``None``."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except ArithmeticError:
        return None
    return number if number.is_finite() and number > 0 else None


async def select_level_plan(
    plan_id: object,
    *,
    market: str,
    pilot_symbols: Sequence[str],
    now: datetime,
    loader: PlanLoader = load_newest_live_plan,
) -> LevelPlanPick:
    """Validate ``plan_id`` and return the pilot's pick, or raise ``LevelPlanRefused``."""
    if isinstance(plan_id, bool) or not isinstance(plan_id, int) or plan_id <= 0:
        raise LevelPlanRefused("plan_id_invalid")
    row = await loader(plan_id)
    return check_plan(
        row,
        market=market,
        pilot_symbols=pilot_symbols,
        now=now,
        requested_id=plan_id,
    )
