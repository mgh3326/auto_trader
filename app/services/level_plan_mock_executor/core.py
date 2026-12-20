"""Pure decision core: plan + quote + journal state -> actions (hk 8211).

No database, clock, network or broker. One episode is one plan version of one
symbol (``symbol`` + ``plan_version``): a buy entry, one target sell and stop
sells. The core says what to do next; the runner does it and re-reads the
journal, so every rule here is testable row by row.

Rules (hk 8211 brief):

* **entry** — a fresh best ask at or below the plan trigger and above the
  invalidation price starts one limit buy at the plan order price, never above
  the plan upper bound; one entry per plan version.
* **target** — only after the entry has a proven fill: a limit sell at the plan
  target for the proven position. A terminal target (filled, expired or refused)
  never blocks a replacement: the remaining proven position gets a new target
  leg, and every earlier target's fills stay in the position.
* **stop** — a fresh best bid at or below the stop price cancels the working
  entry and target, then one limit sell for the remaining proven position at
  ``min(bid, stop)``. A stop leg latches the episode: no new entry or target.
* **expiry** — cancels a working entry only. **supersede** — a newer plan version
  of the symbol never starts an entry; a working entry of the old version is
  cancelled; exits (target, stop) continue.
* an unresolved (``sending``/``uncertain``) leg blocks the episode: nothing is
  resent, cancelled or sold until broker evidence resolves it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from hashlib import sha256
from typing import Final, Literal

from app.services.level_plan_mock_executor.constants import LOCKED_LIMITS
from app.services.level_plans import trigger_rules

__all__ = [
    "Cancel",
    "Decision",
    "Episode",
    "LegView",
    "Place",
    "PlanView",
    "Retire",
    "decide",
    "entry_precheck",
    "level_refusal",
    "QUOTE_AGE_CEILING",
    "quote_problem",
]

WORKING: Final = frozenset({"accepted", "partially_filled"})
UNRESOLVED: Final = frozenset({"sending", "uncertain"})
TERMINAL: Final = frozenset({"filled", "canceled", "rejected", "closed"})

_ZERO: Final = Decimal(0)


ORDER_STYLE_RULE = "SHA-256 of UTF-8 market|symbol|plan_version, first byte even = passive, odd = marketable"


def order_style(
    market: str, symbol: str, plan_version: int
) -> Literal["passive", "marketable"]:
    digest = sha256(f"{market}|{symbol}|{plan_version}".encode()).digest()
    return "marketable" if digest[0] % 2 else "passive"


def _dec(value: object) -> Decimal | None:
    if value is None:
        return None
    return Decimal(str(value))


@dataclass(frozen=True, slots=True)
class PlanView:
    """The plan fields an episode needs; also the journal snapshot of them."""

    plan_id: int
    batch_id: int | None
    scoring_run_id: str | None
    market: str
    symbol: str
    version: int
    rule_version: str
    state: str
    side: str
    account_type: str | None
    session: str | None
    venue: str | None
    trigger_kind: str | None
    trigger_params: dict[str, str] | None
    price_method: str | None
    price_lower: Decimal | None
    price_upper: Decimal | None
    quantity: Decimal | None
    target_price: Decimal | None
    stop_price: Decimal | None
    invalidation_price: Decimal | None
    expiry: datetime | None
    mock_only: bool
    scoring_rank: int | None = None

    def snapshot(self) -> dict:
        """JSON-safe copy frozen into the journal at entry time."""

        def text(value: object) -> str | None:
            return None if value is None else str(value)

        return {
            "plan_id": self.plan_id,
            "batch_id": self.batch_id,
            "scoring_run_id": self.scoring_run_id,
            "market": self.market,
            "symbol": self.symbol,
            "version": self.version,
            "rule_version": self.rule_version,
            "state": self.state,
            "side": self.side,
            "account_type": self.account_type,
            "session": self.session,
            "venue": self.venue,
            "trigger_kind": self.trigger_kind,
            "trigger_params": self.trigger_params,
            "price_method": self.price_method,
            "price_lower": text(self.price_lower),
            "price_upper": text(self.price_upper),
            "quantity": text(self.quantity),
            "target_price": text(self.target_price),
            "stop_price": text(self.stop_price),
            "invalidation_price": text(self.invalidation_price),
            "expiry": None if self.expiry is None else self.expiry.isoformat(),
            "mock_only": self.mock_only,
            "scoring_rank": self.scoring_rank,
        }

    @classmethod
    def from_snapshot(cls, data: dict) -> PlanView:
        expiry = data.get("expiry")
        return cls(
            plan_id=int(data["plan_id"]),
            batch_id=data.get("batch_id"),
            scoring_run_id=data.get("scoring_run_id"),
            market=data["market"],
            symbol=data["symbol"],
            version=int(data["version"]),
            rule_version=data["rule_version"],
            state=data["state"],
            side=data["side"],
            account_type=data.get("account_type"),
            session=data.get("session"),
            venue=data.get("venue"),
            trigger_kind=data.get("trigger_kind"),
            trigger_params=data.get("trigger_params"),
            price_method=data.get("price_method"),
            price_lower=_dec(data.get("price_lower")),
            price_upper=_dec(data.get("price_upper")),
            quantity=_dec(data.get("quantity")),
            target_price=_dec(data.get("target_price")),
            stop_price=_dec(data.get("stop_price")),
            invalidation_price=_dec(data.get("invalidation_price")),
            expiry=None if expiry is None else datetime.fromisoformat(expiry),
            mock_only=bool(data["mock_only"]),
            scoring_rank=data.get("scoring_rank"),
        )


@dataclass(frozen=True, slots=True)
class LegView:
    """One journaled order of an episode."""

    leg: str  # entry | target | stop
    seq: int
    client_order_id: str
    status: str
    side: str
    qty: Decimal
    price: Decimal
    filled_qty: Decimal = _ZERO
    #: Quantity actually received (buy fills net of a base-asset commission).
    net_qty: Decimal | None = None
    #: Positively proven to have stopped before the POST (zero fill, no order). Such
    #: a leg consumed no send, so it does not spend the stop attempt budget.
    no_order: bool = False
    #: A stop trigger was journaled before this leg was cancelled for it, so the
    #: stop stays latched even if the quote that fired it is gone by the next pass.
    stop_cancel: bool = False
    #: ``<KST date>:<filled qty>`` of the last cancel sent for this leg. A venue
    #: that sets ``cancel_once_per_day`` sends no second cancel while the date and
    #: the proven fill are unchanged.
    cancel_sent: str | None = None
    #: ``<KST date>:<filled qty>:<n>``: n cancels the service refused that day.
    cancel_failed: str | None = None
    stop_fill_observed_at: str | None = None
    stop_fill_pending: bool = False
    stop_broker_fill_recorded: bool = False

    @property
    def working(self) -> bool:
        return self.status in WORKING

    @property
    def received(self) -> Decimal:
        return self.filled_qty if self.net_qty is None else self.net_qty


@dataclass(frozen=True, slots=True)
class Episode:
    plan: PlanView
    entry: LegView | None = None
    target: LegView | None = None
    stops: tuple[LegView, ...] = ()
    #: Every target row of the episode, oldest first (``target`` is the newest).
    #: An expired or never-sent target is kept, not replaced in place: its fills
    #: stay in the position and a replacement target gets its own leg index.
    targets: tuple[LegView, ...] = ()

    @property
    def sell_targets(self) -> tuple[LegView, ...]:
        return self.targets or (() if self.target is None else (self.target,))

    @property
    def legs(self) -> tuple[LegView, ...]:
        return tuple(
            leg
            for leg in (self.entry, *self.sell_targets, *self.stops)
            if leg is not None
        )

    @property
    def position(self) -> Decimal:
        """Proven quantity still held: the entry's receipt less every sell fill."""
        if self.entry is None:
            return _ZERO
        sold = sum(
            (leg.filled_qty for leg in (*self.sell_targets, *self.stops)),
            _ZERO,
        )
        return max(_ZERO, self.entry.received - sold)


@dataclass(frozen=True, slots=True)
class Place:
    """Send (or resume) one limit order. ``price`` is unrounded plan/quote value."""

    leg: str
    seq: int
    side: str
    price: Decimal
    qty: Decimal
    reason: str


@dataclass(frozen=True, slots=True)
class Cancel:
    leg: str
    seq: int
    reason: str


@dataclass(frozen=True, slots=True)
class Retire:
    """Close a never-sent planned exit leg (recorder proves no send)."""

    leg: str
    seq: int
    reason: str


Action = Place | Cancel | Retire


@dataclass(frozen=True, slots=True)
class Decision:
    actions: tuple[Action, ...] = ()
    #: Why nothing (more) is done, or the rule that produced the actions.
    reason: str = ""
    stop_cooldown_until: datetime | None = None


def _hold(reason: str) -> Decision:
    return Decision((), reason)


def stop_cooldown_hold(now: datetime, until: datetime | None) -> Decision | None:
    if until is not None and now < until:
        return Decision(reason="stop_cooldown", stop_cooldown_until=until)
    return None


#: Oldest quote that may start an order (the plan constant, one definition).
QUOTE_AGE_CEILING = timedelta(seconds=trigger_rules.QUOTE_MAX_AGE_SECONDS)


def quote_problem(
    quote: trigger_rules.Quote | None, plan: PlanView, now: datetime
) -> str | None:
    """Closed reason a quote may not start an order; ``None`` when it may."""
    if quote is None:
        return "quote_unavailable"
    params = plan.trigger_params or {}
    if quote.session != params.get("session"):
        return "quote_other_session"
    if quote.venue != params.get("venue"):
        return "quote_other_venue"
    observed = quote.observed_at
    if observed is None or observed.utcoffset() is None or now.utcoffset() is None:
        return "quote_time_unknown"
    try:
        # One ceiling for every venue: a plan may ask for a fresher quote, never an
        # older one than the 5 s the venues' send checks accept (hk 8683).
        max_age = min(
            timedelta(seconds=int(params["max_quote_age_seconds"])), QUOTE_AGE_CEILING
        )
    except (KeyError, ValueError):
        return "max_quote_age_unknown"
    age = now - observed
    if age < timedelta(0):
        return "quote_from_future"
    if age > max_age:
        return "quote_stale"
    return None


def _shape_problem(plan: PlanView) -> str | None:
    """Why a plan cannot be executed as a Binance spot buy; ``None`` when it can."""
    if plan.state != "active":
        return "plan_not_active"
    if plan.side != "buy" or not plan.mock_only:
        return "plan_not_mock_buy"
    if plan.trigger_kind != trigger_rules.BUY_TRIGGER_KIND:
        return "trigger_not_supported"
    if plan.price_method != trigger_rules.BUY_PRICE_METHOD:
        return "price_method_not_supported"
    if not plan.trigger_params:
        return "trigger_params_missing"
    required = (
        plan.price_lower,
        plan.price_upper,
        plan.quantity,
        plan.target_price,
        plan.stop_price,
        plan.invalidation_price,
        plan.expiry,
    )
    if any(value is None for value in required):
        return "plan_field_missing"
    assert plan.price_lower is not None and plan.price_upper is not None
    if not (0 < plan.price_lower <= plan.price_upper) or (plan.quantity or 0) <= 0:
        return "plan_bounds_invalid"
    return None


def entry_precheck(plan: PlanView, now: datetime, superseded: bool) -> str | None:
    """Why a plan cannot start an entry before any quote is read; ``None`` if it may."""
    if superseded:
        return "superseded"
    problem = _shape_problem(plan)
    if problem is not None:
        return problem
    assert plan.expiry is not None
    if now >= plan.expiry:
        return "expired"
    return None


def _entry_gate(
    plan: PlanView,
    quote: trigger_rules.Quote | None,
    now: datetime,
    superseded: bool,
    marketable: bool,
    notional_cap: Decimal | None = None,
) -> tuple[Decimal | None, str]:
    """(limit price, reason). A ``None`` price means the entry must not start."""
    blocked = entry_precheck(plan, now, superseded)
    if blocked is not None:
        return None, blocked
    assert plan.trigger_params is not None
    assert plan.price_lower is not None and plan.price_upper is not None
    problem = quote_problem(quote, plan, now)
    if problem is not None:
        return None, problem
    assert quote is not None
    ask = quote.best_ask
    if marketable:
        if ask is None or ask <= 0:
            return None, "best_ask_missing"
        if ask > plan.price_upper:
            return None, "ask_above_cap"
        price, reason = ask, "ask_at_or_below_cap"
    else:
        verdict = trigger_rules.evaluate(
            trigger_kind=plan.trigger_kind or "",
            trigger_params=plan.trigger_params,
            price_lower=plan.price_lower,
            price_upper=plan.price_upper,
            quote=quote,
            now=now,
        )
        if verdict.action != "fire" or verdict.order_price is None:
            return None, verdict.reason
        price, reason = min(verdict.order_price, plan.price_upper), verdict.reason
    assert ask is not None
    refusal = level_refusal(
        plan, ask=ask, bid=quote.best_bid, price=price, notional_cap=notional_cap
    )
    if refusal is not None:
        return None, refusal
    return price, reason


def level_refusal(
    plan: PlanView,
    *,
    ask: Decimal,
    bid: Decimal | None,
    price: Decimal,
    notional_cap: Decimal | None = None,
) -> str | None:
    """Why the plan's own levels or the locked cap refuse an entry at ``price``."""
    assert plan.invalidation_price is not None and plan.stop_price is not None
    assert plan.quantity is not None
    if ask <= plan.invalidation_price:
        return "invalidated"
    if bid is not None and bid <= plan.stop_price:
        return "bid_at_or_below_stop"
    if price * plan.quantity > (
        LOCKED_LIMITS["max_order_notional_usdt"]
        if notional_cap is None
        else notional_cap
    ):
        return "notional_cap"
    return None


def decide(
    *,
    episode: Episode,
    quote: trigger_rules.Quote | None,
    now: datetime,
    superseded: bool,
    entries_left: int,
    marketable: bool = False,
    notional_cap: Decimal | None = None,
    replace_day_targets: bool = False,
    manage_only: bool = False,
    stop_cooldown_until: datetime | None = None,
) -> Decision:
    """The next actions of one episode; empty means hold (reason says why)."""
    plan = episode.plan
    entry, stops = episode.entry, episode.stops
    targets = episode.sell_targets
    target = targets[-1] if targets else None

    for leg in episode.legs:
        if leg.status in UNRESOLVED:
            return _hold(f"leg_unresolved:{leg.leg}")

    if manage_only:
        if entry is not None and entry.working:
            if superseded:
                return Decision((Cancel("entry", 0, "superseded"),), "manage")
            if plan.expiry is not None and now >= plan.expiry:
                return Decision((Cancel("entry", 0, "expired"),), "manage")
        return _hold("manage_only")

    if entry is None:
        if blocked := stop_cooldown_hold(now, stop_cooldown_until):
            return blocked
        if entries_left <= 0:
            return _hold("entry_budget_exhausted")
        price, reason = _entry_gate(
            plan, quote, now, superseded, marketable, notional_cap
        )
        if price is None:
            return _hold(reason)
        assert plan.quantity is not None
        return Decision(
            (Place("entry", 0, "buy", price, plan.quantity, reason),), "entry"
        )

    stop = plan.stop_price
    problem = quote_problem(quote, plan, now)
    bid = quote.best_bid if (quote is not None and problem is None) else None
    stop_hit = bid is not None and stop is not None and bid <= stop
    latched = bool(stops) or any(leg.stop_cancel for leg in episode.legs)

    if latched or stop_hit:
        return _decide_stop(episode, bid, stop_hit)

    actions: list[Action] = []
    # A never-sent leg keeps its journaled size. Only marketable entries reprice.
    if entry.status == "planned":
        if blocked := stop_cooldown_hold(now, stop_cooldown_until):
            return blocked
        price, reason = _entry_gate(
            plan, quote, now, superseded, marketable, notional_cap
        )
        if price is None:
            return _hold(
                reason
                if reason == "ask_above_cap"
                else f"entry_planned_waiting:{reason}"
            )
        return Decision(
            (
                Place(
                    "entry",
                    0,
                    "buy",
                    price if marketable else entry.price,
                    entry.qty,
                    "entry_resume",
                ),
            ),
            "entry_resume",
        )
    if entry.working:
        if superseded:
            actions.append(Cancel("entry", 0, "superseded"))
        elif plan.expiry is not None and now >= plan.expiry:
            actions.append(Cancel("entry", 0, "expired"))
    if target is not None and target.status == "planned":
        actions.append(
            Place(
                "target",
                target.seq,
                "sell",
                target.price,
                target.qty,
                "target_resume",
            )
        )
    if actions:
        return Decision(tuple(actions), "manage")

    replaceable = target is None or (
        replace_day_targets and not target.working and target.status in TERMINAL
    )
    if (
        replaceable
        and not entry.working
        and entry.status in TERMINAL
        and entry.filled_qty > 0
        and episode.position > 0
        and plan.target_price is not None
    ):
        return Decision(
            (
                Place(
                    "target",
                    len(targets),
                    "sell",
                    plan.target_price,
                    episode.position,
                    "target_after_fill" if target is None else "target_replacement",
                ),
            ),
            "target",
        )
    if entry.working:
        return _hold("entry_working")
    if target is not None and target.working:
        return _hold("target_working")
    return _hold("nothing_to_do")


def _decide_stop(episode: Episode, bid: Decimal | None, stop_hit: bool) -> Decision:
    """Latched stop path: cancel working entry/targets, then sell the position."""
    plan = episode.plan
    entry, stops = episode.entry, episode.stops
    assert entry is not None and plan.stop_price is not None

    cancels: list[Action] = []
    if entry.working:
        cancels.append(Cancel("entry", 0, "stop"))
    for target in episode.sell_targets:
        if target.working:
            cancels.append(Cancel("target", target.seq, "stop"))
        elif target.status == "planned":
            cancels.append(Retire("target", target.seq, "stop"))
    if cancels:
        return Decision(tuple(cancels), "stop_cancel")

    if stops and stops[-1].status == "planned":
        leg = stops[-1]
        return Decision(
            (Place("stop", leg.seq, "sell", leg.price, leg.qty, "stop_resume"),),
            "stop_resume",
        )
    if any(leg.working for leg in stops):
        return _hold("stop_working")
    position = episode.position
    if position <= 0:
        return _hold("flat")
    sent = [leg for leg in stops if not leg.no_order]
    if len(sent) >= LOCKED_LIMITS["max_stop_attempts"]:
        return _hold("stop_attempts_exhausted")
    if bid is None:
        return _hold("stop_waiting_for_fresh_quote")
    price = min(bid, plan.stop_price)
    reason = "stop_bid_at_or_below_stop" if stop_hit else "stop_latched_remainder"
    return Decision(
        (Place("stop", len(stops), "sell", price, position, reason),), "stop"
    )
