"""Journal identities and episode views over ``review.mock_strategy_orders``.

The recorder stays the only writer. This module only derives deterministic
client order ids, builds the immutable intent of a leg and reads the journal's
rows back into ``core.Episode`` values.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from app.services.level_plan_mock_executor.constants import (
    ARMS,
    CLIENT_ID_PREFIX,
    LOCKED_LIMITS,
    STRATEGY_PREFIX,
    VENUE_ALPACA_PAPER,
)
from app.services.level_plan_mock_executor.core import (
    UNRESOLVED,
    Episode,
    LegView,
    PlanView,
)
from app.services.mock_strategy.recorder import OrderIntent

LEGS = ("entry", "target", "stop")


ARM_PATTERN = re.compile(r"[a-z0-9_]{1,24}")


def validate_arm(arm: str | None) -> str | None:
    """An optional comparison-arm label (hk 8225); ``None`` is the default arm."""
    if arm is not None and ARM_PATTERN.fullmatch(arm) is None:
        raise ValueError("arm must match [a-z0-9_]{1,24}")
    return arm


def client_order_id(
    venue: str,
    plan_id: int,
    version: int,
    leg: str,
    seq: int,
    arm: str | None = None,
    account_ref: str | None = None,
) -> str:
    """Deterministic id from (plan, version, leg, seq); within the venue's 36 chars.

    A venue that binds ids to the account (Alpaca paper) passes its
    ``account_ref`` so another account cannot derive or claim its journal ids.
    """
    if leg not in LEGS:
        raise ValueError("unknown leg")
    text = f"level-plan-mock|{venue}|{plan_id}|{version}|{leg}|{seq}"
    if validate_arm(arm) is not None:
        text += f"|arm={arm}"
    if account_ref is not None:
        text += f"|account={account_ref}"
    digest = hashlib.sha256(text.encode()).hexdigest()[:22]
    return f"{CLIENT_ID_PREFIX}-{leg[0]}{seq}-{digest}"


_LEG_BY_INITIAL = {leg[0]: leg for leg in LEGS}
_CLIENT_ID = re.compile(rf"{CLIENT_ID_PREFIX}-([a-z])\d+-[0-9a-f]{{22}}")


def leg_of_client_order_id(client_order_id: str) -> str:
    """The leg (entry/target/stop) a client order id of this executor was derived for."""
    match = _CLIENT_ID.fullmatch(client_order_id)
    if match is None or match.group(1) not in _LEG_BY_INITIAL:
        raise ValueError("not a level-plan mock executor client order id")
    return _LEG_BY_INITIAL[match.group(1)]


def strategy_id(plan: PlanView, arm: str | None = None, *, paired: bool = True) -> str:
    base = f"{STRATEGY_PREFIX}{plan.rule_version}"
    if paired and arm in ARMS:
        return f"{STRATEGY_PREFIX}v1.{arm}"
    return base if validate_arm(arm) is None else f"{base}.{arm}"


def strategy_for(venue: str, plan: PlanView, arm: str | None = None) -> str:
    """The strategy label the journal and the venue attribution both record.

    The paired comparison arms of the Alpaca paper venue keep their
    ``level_plan.v1.<arm>`` namespace; every other venue (and the unlabelled
    arm) uses ``level_plan.<rule_version>[.<arm>]``.
    """
    return strategy_id(plan, arm, paired=venue == VENUE_ALPACA_PAPER)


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
    arm: str | None = None,
    bind_account: bool = False,
    order_style: str | None = None,
    extra_meta: dict | None = None,
) -> OrderIntent:
    """The immutable journal intent of one leg of an episode.

    ``plan`` is the episode's origin plan (the one that started the entry), so
    every leg of one episode derives its id from the same plan id.
    """
    return OrderIntent(
        strategy_id=strategy_for(venue, plan, arm),
        venue=venue,
        account_ref=account_ref,
        episode_id=episode_id(plan),
        symbol=plan.symbol,
        side=side,
        qty=qty,
        notional=None,
        client_order_id=client_order_id(
            venue,
            plan.plan_id,
            plan.version,
            leg,
            seq,
            arm,
            account_ref if bind_account else None,
        ),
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
            **({} if arm is None else {"arm": arm}),
            **({} if order_style is None else {"order_style": order_style}),
            **(extra_meta or {}),
        },
    )


def is_executor_leg(row: Any) -> bool:
    meta = row.meta or {}
    return (
        str(row.strategy_id).startswith(STRATEGY_PREFIX)
        and meta.get("executor") == "level_plan_mock"
        and meta.get("leg") in LEGS
    )


class StopCooldownUnknown(ValueError):
    """The journal could not establish a safe entry time."""


def _parse_observation_time(stamp: Any) -> datetime:
    observed_at = (
        stamp if isinstance(stamp, datetime) else datetime.fromisoformat(stamp)
    )
    if observed_at.utcoffset() is None:
        raise ValueError("stop fill observation timestamp has no offset")
    return observed_at.astimezone(UTC)


def stop_cooldown_until(
    rows: Iterable[Any],
    *,
    venue: str,
    account_ref: str,
    strategy_id: str,
    symbol: str,
) -> datetime | None:
    """Anchor each stopped episode at the first journaled observation of its stop fill."""
    first_fills: dict[str, datetime] = {}
    try:
        for row in rows:
            if (
                row.venue != venue
                or row.account_ref != account_ref
                or row.strategy_id != strategy_id
                or row.symbol != symbol
                or row.side != "sell"
                or not is_executor_leg(row)
                or row.meta["leg"] != "stop"
            ):
                continue
            if row.status in UNRESOLVED:
                raise StopCooldownUnknown
            if Decimal(row.meta.get("filled_qty", "0")) <= 0:
                continue
            meta = row.meta or {}
            observation_keys = (
                "first_stop_fill_observed_at",
                "fill_observed_at",
            )
            present_observation_key = next(
                (key for key in observation_keys if key in meta), None
            )
            if present_observation_key is not None:
                stamp = meta[present_observation_key]
            else:
                # Legs written before hk 8790 have no fill observation key. Their
                # original journal timestamp is the only available anchor; the
                # recording delay may place it seconds before the fill.
                stamp = meta.get("recorded_at")
            observed_at = _parse_observation_time(stamp)
            first_fills[row.episode_id] = min(
                observed_at, first_fills.get(row.episode_id, observed_at)
            )
        if first_fills:
            return max(first_fills.values()) + timedelta(
                hours=LOCKED_LIMITS["stop_cooldown_hours"]
            )
    except StopCooldownUnknown:
        raise
    except (TypeError, ValueError, ArithmeticError) as exc:
        raise StopCooldownUnknown from exc
    return None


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
        # a stop trigger journaled before a cancel, or the planned target the stop
        # retired (the recorder commits that as retired_reason="stop")
        stop_cancel=bool(meta.get("stop_cancel"))
        or meta.get("retired_reason") == "stop",
        cancel_sent=meta.get("cancel_sent"),
        cancel_failed=meta.get("cancel_failed"),
        stop_fill_observed_at=(
            meta.get("first_stop_fill_observed_at") or meta.get("fill_observed_at")
            if meta["leg"] == "stop"
            else None
        ),
        no_order=(
            row.status == "rejected"
            and meta.get("broker_status") == "pre_dispatch_refused"
            and Decimal(meta.get("filled_qty", "0")) == 0
        ),
    )


def build_episodes(
    rows: Iterable[Any], arm: str | None = None
) -> dict[tuple[str, int], Episode]:
    """Group the executor's journal rows by (symbol, plan version).

    Each arm label owns its original orders and fill quantities.

    The plan snapshot frozen into the journal at entry time is the episode's
    plan: exits never depend on a later batch still carrying the symbol.
    """
    grouped: dict[tuple[str, int], list[Any]] = {}
    for row in rows:
        if is_executor_leg(row) and row.meta.get("arm") == arm:
            key = episode_key(row.symbol, row.meta["plan_version"])
            grouped.setdefault(key, []).append(row)
    episodes: dict[tuple[str, int], Episode] = {}
    for key, group in grouped.items():
        group.sort(key=lambda r: (LEGS.index(r.meta["leg"]), int(r.meta["seq"])))
        plan = PlanView.from_snapshot(group[0].meta["plan"])
        entry = None
        targets: list[LegView] = []
        stops: list[LegView] = []
        for row in group:
            view = _leg_view(row)
            if view.leg == "entry":
                entry = view
            elif view.leg == "target":
                targets.append(view)
            else:
                stops.append(view)
        episodes[key] = Episode(
            plan,
            entry,
            targets[-1] if targets else None,
            tuple(stops),
            tuple(targets),
        )
    return episodes
