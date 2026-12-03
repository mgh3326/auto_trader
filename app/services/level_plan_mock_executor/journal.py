"""Journal identities and episode views over ``review.mock_strategy_orders``.

The recorder stays the only writer. This module only derives deterministic
client order ids, builds the immutable intent of a leg and reads the journal's
rows back into ``core.Episode`` values.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from datetime import datetime
from decimal import Decimal
from typing import Any

from app.services.level_plan_mock_executor.constants import (
    CLIENT_ID_PREFIX,
    STRATEGY_PREFIX,
)
from app.services.level_plan_mock_executor.core import (
    Episode,
    LegView,
    PlanView,
)
from app.services.mock_strategy.recorder import OrderIntent

LEGS = ("entry", "target", "stop")


def client_order_id(venue: str, plan_id: int, version: int, leg: str, seq: int) -> str:
    """Deterministic id from (plan, version, leg, seq); within the venue's 36 chars."""
    if leg not in LEGS:
        raise ValueError("unknown leg")
    digest = hashlib.sha256(
        f"level-plan-mock|{venue}|{plan_id}|{version}|{leg}|{seq}".encode()
    ).hexdigest()[:22]
    return f"{CLIENT_ID_PREFIX}-{leg[0]}{seq}-{digest}"


def strategy_id(plan: PlanView) -> str:
    return f"{STRATEGY_PREFIX}{plan.rule_version}"


def episode_id(plan: PlanView) -> str:
    return f"lp-{plan.symbol}-v{plan.version}-p{plan.plan_id}"[:128]


def episode_key(symbol: str, version: int) -> tuple[str, int]:
    return symbol, int(version)


def leg_intent(
    *,
    venue: str,
    account_ref: str,
    plan: PlanView,
    leg: str,
    seq: int,
    side: str,
    qty: Decimal,
    price: Decimal,
    recorded_at: datetime,
) -> OrderIntent:
    """The immutable journal intent of one leg of an episode.

    ``plan`` is the episode's origin plan (the one that started the entry), so
    every leg of one episode derives its id from the same plan id.
    """
    return OrderIntent(
        strategy_id=strategy_id(plan),
        venue=venue,
        account_ref=account_ref,
        episode_id=episode_id(plan),
        symbol=plan.symbol,
        side=side,
        qty=qty,
        notional=None,
        client_order_id=client_order_id(venue, plan.plan_id, plan.version, leg, seq),
        exit_due_at=None,
        meta={
            "executor": "level_plan_mock",
            "plan_id": plan.plan_id,
            "plan_version": plan.version,
            "batch_id": plan.batch_id,
            "scoring_run_id": plan.scoring_run_id,
            "leg": leg,
            "seq": seq,
            "limit_price": str(price),
            "plan": plan.snapshot(),
            "recorded_at": recorded_at.isoformat(),
        },
    )


def _is_ours(row: Any) -> bool:
    meta = row.meta or {}
    return (
        str(row.strategy_id).startswith(STRATEGY_PREFIX)
        and meta.get("executor") == "level_plan_mock"
        and meta.get("leg") in LEGS
    )


def _leg_view(row: Any) -> LegView:
    meta = row.meta
    net = meta.get("net_qty")
    return LegView(
        leg=meta["leg"],
        seq=int(meta["seq"]),
        client_order_id=row.client_order_id,
        status=row.status,
        side=row.side,
        qty=row.qty,
        price=Decimal(meta["limit_price"]),
        filled_qty=Decimal(meta.get("filled_qty", "0")),
        net_qty=None if net is None else Decimal(net),
    )


def build_episodes(rows: Iterable[Any]) -> dict[tuple[str, int], Episode]:
    """Group the executor's journal rows by (symbol, plan version).

    The plan snapshot frozen into the journal at entry time is the episode's
    plan: exits never depend on a later batch still carrying the symbol.
    """
    grouped: dict[tuple[str, int], list[Any]] = {}
    for row in rows:
        if _is_ours(row):
            key = episode_key(row.symbol, row.meta["plan_version"])
            grouped.setdefault(key, []).append(row)
    episodes: dict[tuple[str, int], Episode] = {}
    for key, group in grouped.items():
        group.sort(key=lambda r: (LEGS.index(r.meta["leg"]), int(r.meta["seq"])))
        plan = PlanView.from_snapshot(group[0].meta["plan"])
        entry = target = None
        stops: list[LegView] = []
        for row in group:
            view = _leg_view(row)
            if view.leg == "entry":
                entry = view
            elif view.leg == "target":
                target = view
            else:
                stops.append(view)
        episodes[key] = Episode(plan, entry, target, tuple(stops))
    return episodes
