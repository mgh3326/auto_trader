"""hk 8004 — a dry replay of level plan triggers through the real E1 gateway.

Everything is in memory: the plan table (rows as the level-plans v2 read API
returns them), the journal, the ledger evidence and a forwarder that only counts.
No database, no broker and no process environment is touched, so it can run
anywhere and prints what a delivery sequence would do:

* ``trigger`` — a trigger event for a plan: the issuer runs, then the intent's
  one entry order goes to the gateway under its plan-derived key;
* ``reconnect`` — the watcher reconnects: a new gateway over the same journal;
* ``restate`` — a later batch restates a plan: a new row that keeps the version
  (hk 8003), so a trigger through it is the same trigger;
* ``publish`` — the producer stores a newer version of a plan;
* ``settle`` — the broker confirmed the cancel of a plan's order and the ledger
  reconciled it (optionally with a filled quantity);
* ``trigger_batch`` — several plans triggered together (``plan_ids``): the issuer
  funds them in scoring-rank order from the account's cash (hk 8027);
* ``cash`` — the broker's orderable cash changes (``krw``: a fill debited it, a
  cancel credited it).

A ``reduce`` row (hk 8063) is replayed the same way: a ``trigger`` event names the
``delivery`` mode (``pre_submit`` or ``trigger``), the ``leg`` (``target`` or ``stop``)
and, for a triggered leg, the book ``quote`` that fired it; ``position`` and
``sellable`` default to the plan's held quantity and the held quantity less what is
already on open sell orders. The replay stands in for Fillwire: it prices the order
with the plan's own trigger rule and sends it through the same gateway.

The gateway, the issuer, the v3 plan guard and the journal rule (a key is never
sent twice) are the production code; only the stores and the forwarder are
stand-ins. ``tests/.../test_level_plan_trigger.py`` proves the same properties
against the test harness the other E1 replays use.
"""

from __future__ import annotations

import contextlib
from collections import Counter
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any, Final
from uuid import UUID

from app.schemas.execution_intent import (
    AmendChild,
    CancelChild,
    LevelPlanIntentV3,
    LevelPlanReduceIntentV3,
    SubmitChild,
    contract_digest,
)
from app.services.execution_intent_gateway.decisions import (
    Child,
    ChildSnapshot,
    ChildState,
    Decision,
    IntentSnapshot,
)
from app.services.execution_intent_gateway.forward_result import ForwardResult
from app.services.execution_intent_gateway.gateway import GatewayOutcome, IntentGateway
from app.services.execution_intent_gateway.level_plan_funding import (
    ALWAYS_HELD,
    CashRead,
    Funding,
    HeldLock,
)
from app.services.execution_intent_gateway.level_plan_issuer import (
    REDUCE_SIDE,
    IssueRequest,
    IssueResult,
    LevelPlanRefused,
    cancel_key,
    check_reduce_row,
    decide_order_price,
    issue_level_plan_intents,
    krx_session_close,
    trigger_child,
)
from app.services.execution_intent_gateway.level_plan_source import (
    LevelPlanRow,
    PriorIntent,
)
from app.services.execution_intent_gateway.plan_binding import (
    decide_under_lock,
    intent_unsettled,
    order_roots,
    snapshot_of_level_plan,
    snapshot_of_level_plan_reduce,
)
from app.services.execution_intent_gateway.query import LedgerEvidence, LedgerOrder
from app.services.execution_intent_gateway.store import (
    Decide,
    IntentConflict,
    IntentJournal,
    Reservation,
)
from app.services.kis_mock_runner.control import KillMode, KillSwitchState
from app.services.level_plans import trigger_rules

GATEWAY_ENV: Final = {"EXECUTION_INTENT_GATEWAY_ENABLED": "true"}
EVENT_KINDS: Final = frozenset(
    {"trigger", "trigger_batch", "reconnect", "restate", "publish", "settle", "cash"}
)
#: The dry run's default orderable cash: a mock account with room for everything.
DEFAULT_CASH_KRW: Final = 100_000_000


class ReplayInputError(ValueError):
    """The scenario is malformed. The CLI exits 2."""


# --- plan rows as the v2 read API returns them -------------------------------------


def _decimal(value: Any) -> Decimal | None:
    return None if value is None else Decimal(str(value))


def _time(value: Any) -> datetime:
    parsed = (
        value if isinstance(value, datetime) else datetime.fromisoformat(str(value))
    )
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def plan_from_api(plan: Mapping[str, Any], response: Mapping[str, Any]) -> LevelPlanRow:
    """One ``plans[]`` item of a ``level-plans/v2`` response, as a stored row."""
    try:
        trigger = plan.get("trigger") or {}
        order_price = plan.get("order_price") or {}
        return LevelPlanRow(
            plan_id=int(plan["plan_id"]),
            batch_id=int(plan["batch_id"]),
            market=str(response["market"]),
            symbol=str(plan["symbol"]),
            plan_version=int(plan["plan_version"]),
            scoring_run_id=(
                None
                if plan.get("scoring_run_id") is None
                else UUID(str(plan["scoring_run_id"]))
            ),
            session_date=date.fromisoformat(str(response["session_date"])),
            cutoff_at=_time(response["cutoff_at"]),
            state=str(plan["state"]),
            reason_code=plan.get("reason_code"),
            session=plan.get("session"),
            venue=plan.get("venue"),
            account_type=plan.get("account_type"),
            side=plan.get("side"),
            rule_version=plan.get("rule_version"),
            horizon=plan.get("horizon"),
            trigger_kind=trigger.get("kind"),
            trigger_params=trigger.get("params"),
            price_method=order_price.get("method"),
            price_lower=_decimal(order_price.get("lower_bound")),
            price_upper=_decimal(order_price.get("upper_bound")),
            quantity=_decimal(plan.get("quantity")),
            valid_until=None if plan.get("expiry") is None else _time(plan["expiry"]),
            invalidation_price=_decimal(plan.get("invalidation_price")),
            mock_only=bool(plan.get("mock_only")),
            data_cutoff=_time(plan["data_cutoff"]),
            scoring_rank=(
                None if plan.get("scoring_rank") is None else int(plan["scoring_rank"])
            ),
            scoring_score=(
                None
                if plan.get("scoring_score") is None
                else str(plan["scoring_score"])
            ),
            price_params=order_price.get("params"),
            stop_price=_decimal(plan.get("stop_price")),
            sell_target_price=_decimal(plan.get("sell_target_price")),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ReplayInputError(f"unreadable plan row: {exc!r}") from exc


# --- the in-memory stand-ins -------------------------------------------------------


class _NoSession:
    """The advisory lock statement is not run: there is no database."""

    async def execute(self, *_: Any) -> None:
        return None


class DryKillSwitch:
    async def read(self) -> KillSwitchState:
        return KillSwitchState(mode=KillMode.ACTIVE, reason="dry run", updated_by="dry")

    async def set_mode(self, **_: Any) -> KillSwitchState:
        raise AssertionError("the dry replay never writes the kill switch")


class DryForwarder:
    """Counts what would have reached the broker. Never sends."""

    def __init__(self) -> None:
        self.sends: Counter[str] = Counter()
        self._order = 9000

    async def submit(
        self, intent: IntentSnapshot, request: SubmitChild
    ) -> ForwardResult:
        self.sends["place"] += 1
        self._order += 1
        return ForwardResult(True, str(self._order), {"dry_run": True})

    async def amend(
        self, intent: IntentSnapshot, request: AmendChild, *, broker_order_id: str
    ) -> ForwardResult:
        raise AssertionError("the dry replay never amends")

    async def cancel(
        self, intent: IntentSnapshot, request: CancelChild, *, broker_order_id: str
    ) -> ForwardResult:
        self.sends["cancel"] += 1
        return ForwardResult(True, broker_order_id, {"dry_run": True})


@dataclass
class _Ledger:
    """The kis_mock ledger a dry run implies: one row per accepted submit."""

    settled: dict[str, int] = field(default_factory=dict)

    def evidence(self, children: Sequence[ChildSnapshot], day: str) -> LedgerEvidence:
        orders: dict[str, tuple[LedgerOrder, ...]] = {}
        filled: dict[tuple[str, str], int] = {}
        for child in children:
            if child.action != "submit" or not child.broker_order_id:
                continue
            root = child.idempotency_key
            if root in self.settled:
                quantity = self.settled[root]
                orders[root] = (
                    LedgerOrder(
                        order_no=child.broker_order_id,
                        status="cancelled",
                        lifecycle_state="cancelled",
                        filled_qty=quantity,
                        broker_cancel_confirmed=True,
                    ),
                )
                if quantity:
                    filled[(child.broker_order_id, day)] = quantity
            else:
                orders[root] = (
                    LedgerOrder(
                        order_no=child.broker_order_id,
                        status="accepted",
                        lifecycle_state="accepted",
                        filled_qty=0,
                    ),
                )
        return LedgerEvidence(
            orders_by_root=orders,
            filled_by_order_day=filled,
            fill_floor_by_order_day=dict(filled),
        )


class DryStore:
    """The journal and the intents. The reserve contract of the SQL store:
    a known key replays (or conflicts), a new one is decided and journaled
    before anything is forwarded.
    """

    def __init__(self, guard: DryPlanGuard | None = None) -> None:
        self.intents: dict[UUID, IntentSnapshot] = {}
        self.digests: dict[UUID, str] = {}
        self.children: list[ChildSnapshot] = []
        self._owner: dict[int, UUID] = {}
        self.guard = guard

    def of(self, intent_id: UUID) -> list[ChildSnapshot]:
        return [c for c in self.children if self._owner[c.child_id] == intent_id]

    async def store_intent(
        self, intent: LevelPlanIntentV3 | LevelPlanReduceIntentV3, *, now: datetime
    ) -> None:
        digest = contract_digest(intent)
        known = self.digests.get(intent.intent_id)
        if known is not None and known != digest:
            raise IntentConflict("intent id is stored with different contents")
        self.digests[intent.intent_id] = digest
        snapshot = (
            snapshot_of_level_plan_reduce(intent)
            if isinstance(intent, LevelPlanReduceIntentV3)
            else snapshot_of_level_plan(intent)
        )
        self.intents.setdefault(intent.intent_id, snapshot)

    async def reserve(
        self, request: Child, *, request_digest: str, decide: Decide, now: datetime
    ) -> Reservation:
        existing = next(
            (c for c in self.children if c.idempotency_key == request.idempotency_key),
            None,
        )
        if existing is not None:
            if existing.request_digest != request_digest:
                return Reservation(conflict=True)
            return Reservation(child=existing)
        intent = self.intents.get(request.intent_id)
        if intent is None:
            from app.services.execution_intent_gateway.decisions import Refusal

            return Reservation(refusal_without_row=Refusal.INTENT_NOT_FOUND)
        decision = None
        if request.action != "cancel" and self.guard is not None:
            refusal = await self.guard.at_reservation(None, intent, request.action)
            decision = None if refusal is None else Decision(refusal=refusal)
        if decision is None:
            decision = decide(intent, self.of(request.intent_id))
        refused = decision.refusal is not None
        child = ChildSnapshot(
            child_id=len(self.children) + 1,
            idempotency_key=request.idempotency_key,
            request_digest=request_digest,
            action=request.action,
            target_idempotency_key=getattr(request, "target_idempotency_key", None),
            quantity=getattr(request, "quantity", None),
            limit_price_krw=getattr(request, "limit_price_krw", None),
            state=ChildState.REFUSED if refused else ChildState.SENDING,
            refusal_reason=decision.refusal.value if decision.refusal else None,
            broker_order_id=None,
            result=None,
            created_at=now,
        )
        self.children.append(child)
        self._owner[child.child_id] = request.intent_id
        return Reservation(intent=intent, child=child, is_new=True, decision=decision)

    async def finish(
        self,
        child_id: int,
        *,
        state: ChildState,
        broker_order_id: str | None,
        result: dict[str, Any],
        now: datetime,
        refusal_reason: str | None = None,
    ) -> bool:
        for index, child in enumerate(self.children):
            if child.child_id == child_id and child.state is ChildState.SENDING:
                self.children[index] = replace(
                    child,
                    state=state,
                    broker_order_id=broker_order_id,
                    result=result,
                    refusal_reason=refusal_reason,
                    finished_at=now,
                )
                return True
        return False

    async def read_intent_journal(self, intent_id: UUID) -> IntentJournal | None:
        intent = self.intents.get(intent_id)
        if intent is None:
            return None
        return IntentJournal(intent=intent, children=tuple(self.of(intent_id)))

    async def read_child(
        self, idempotency_key: str
    ) -> tuple[UUID, ChildSnapshot] | None:
        for child in self.children:
            if child.idempotency_key == idempotency_key:
                return self._owner[child.child_id], child
        return None


class DryPlanGuard:
    """The v3 guard over the in-memory plan table and journal."""

    def __init__(self, world: DryWorld) -> None:
        self._world = world

    async def latest_change_seq(self, session: Any, intent: IntentSnapshot) -> Any:
        return self._world.latest(intent.symbol)

    async def prior_unsettled(self, session: Any, intent: IntentSnapshot) -> bool:
        world = self._world
        for other in world.store.intents.values():
            if (
                other.intent_id == intent.intent_id
                or other.schema_version != 3
                or (other.plan_account_ref, other.symbol, other.plan_venue)
                != (intent.plan_account_ref, intent.symbol, intent.plan_venue)
            ):
                continue
            children = world.store.of(other.intent_id)
            evidence = world.ledger.evidence(children, world.day_text)
            terminal = {
                root: bool(evidence.orders_by_root.get(root))
                and all(
                    row.lifecycle_state == "cancelled"
                    and row.broker_cancel_confirmed is True
                    for row in evidence.orders_by_root[root]
                )
                for root in order_roots(children)
            }
            if intent_unsettled(children, terminal):
                return True
        return False

    async def at_reservation(
        self, session: Any, intent: IntentSnapshot, action: str
    ) -> Any:
        return await decide_under_lock(_NoSession(), self, intent, action)  # type: ignore[arg-type]

    def pre_send(self, intent: IntentSnapshot, action: str) -> Any:
        import contextlib

        @contextlib.asynccontextmanager
        async def hook() -> Any:
            yield await decide_under_lock(_NoSession(), self, intent, action)  # type: ignore[arg-type]

        return hook()


class DryWorld:
    """The plan table, journal, ledger and gateway of one replay."""

    def __init__(
        self,
        rows: Sequence[LevelPlanRow],
        *,
        now: datetime,
        cash_krw: int = DEFAULT_CASH_KRW,
    ) -> None:
        self.now = now
        self.cash_krw = cash_krw
        self.rows: dict[int, LevelPlanRow] = {row.plan_id: row for row in rows}
        #: A reduce plan's ``(held, sellable)`` as its ``held`` record states them
        #: (held, and held less what the sell orders already hold).
        self.held: dict[int, tuple[int, int]] = {}
        self.ledger = _Ledger()
        self.forwarder = DryForwarder()
        self.guard = DryPlanGuard(self)
        self.store = DryStore(self.guard)
        self.gateway = self.new_gateway()
        self.day_text = now.astimezone(_kst()).strftime("%Y%m%d")

    def new_gateway(self) -> IntentGateway:
        return IntentGateway(
            store=self.store,  # type: ignore[arg-type]
            forwarders={"kis_mock": self.forwarder},
            kill_switch=DryKillSwitch(),  # type: ignore[arg-type]
            environment=GATEWAY_ENV,
            clock=lambda: self.now,
            plan_guard=self.guard,  # type: ignore[arg-type]
        )

    def latest(self, symbol: str) -> int | None:
        versions = [r.plan_version for r in self.rows.values() if r.symbol == symbol]
        return max(versions, default=None)

    # PlanSource
    async def plan(self, plan_id: int) -> LevelPlanRow | None:
        return self.rows.get(plan_id)

    async def latest_version(self, *, market: str, symbol: str) -> int | None:
        return self.latest(symbol)

    async def intent(self, intent_id: UUID) -> IntentSnapshot | None:
        return self.store.intents.get(intent_id)

    async def other_intents(
        self, *, account_ref: str, symbol: str, venue: str, exclude: UUID
    ) -> list[PriorIntent]:
        found: list[PriorIntent] = []
        for intent in self.store.intents.values():
            if (
                intent.intent_id == exclude
                or intent.schema_version != 3
                or (intent.plan_account_ref, intent.symbol, intent.plan_venue)
                != (account_ref, symbol, venue)
            ):
                continue
            row = self.rows.get(intent.level_plan_id or -1)
            found.append(
                PriorIntent(
                    intent=intent,
                    children=tuple(self.store.of(intent.intent_id)),
                    batch_session_date=None if row is None else row.session_date,
                )
            )
        return found

    async def account_buy_intents(self, *, since: datetime) -> list[PriorIntent]:
        return [
            PriorIntent(
                intent=intent,
                children=tuple(self.store.of(intent.intent_id)),
                batch_session_date=None,
            )
            for intent in self.store.intents.values()
            if intent.account == "kis_mock"
            and intent.side == "buy"
            and intent.expires_at >= since
        ]

    # EvidenceReader
    async def read(
        self, intent: IntentSnapshot, children: Sequence[ChildSnapshot]
    ) -> LedgerEvidence:
        return self.ledger.evidence(children, self.day_text)


class _DryCash:
    """The broker's orderable cash: whatever the scenario last set."""

    def __init__(self, world: DryWorld) -> None:
        self._world = world

    async def read(self) -> CashRead:
        return CashRead(orderable_krw=self._world.cash_krw, read_at=self._world.now)


class _DryLock:
    """There is one process: the account lock has nothing to serialize."""

    @contextlib.asynccontextmanager
    async def hold(self, account_ref: str) -> AsyncIterator[HeldLock]:
        yield ALWAYS_HELD


def _kst() -> Any:
    from zoneinfo import ZoneInfo

    return ZoneInfo("Asia/Seoul")


def _all_open(day: date) -> tuple[str, datetime | None]:
    """The dry replay trusts its scenario clock: a session that closes at 15:30 KST."""
    from datetime import time

    return "open", datetime.combine(day, time(15, 30), _kst()).astimezone(UTC)


def _opens_at_nine(day: date) -> datetime | None:
    """... and opens at 09:00 KST, the open a resting take-profit waits for."""
    from datetime import time

    return datetime.combine(day, time(9, 0), _kst()).astimezone(UTC)


# --- a reduce trigger (the Fillwire stand-in) -------------------------------------------


def _request(
    world: DryWorld, event: Mapping[str, Any], plan_id: int, account_ref: str
) -> IssueRequest:
    """The issue request of one trigger event.

    A buy takes only its ``position``. A reduce names its delivery mode and leg, and
    carries the broker's holding and sellable quantity (defaulting to the plan's own
    ``held`` record) and the book quote that fired a triggered leg.
    """
    row = world.rows.get(plan_id)
    if row is None or row.side != REDUCE_SIDE:
        return IssueRequest(
            plan_id=plan_id,
            position=int(event.get("position", 0)),
            account_ref=account_ref,
        )
    held, available = world.held.get(plan_id, (0, 0))
    if not held and row.quantity is not None:
        held = available = int(row.quantity)
    position = int(event.get("position", held))
    sellable = event.get("sellable", available if "position" not in event else position)
    return IssueRequest(
        plan_id=plan_id,
        position=position,
        account_ref=account_ref,
        delivery=event.get("delivery"),
        leg=event.get("leg"),
        sellable=None if sellable is None else int(sellable),
        quote=_quote(event.get("quote"), row, world.now),
    )


def _quote(raw: Any, row: LevelPlanRow, now: datetime) -> trigger_rules.Quote | None:
    if raw is None:
        return None
    if not isinstance(raw, Mapping):
        raise ReplayInputError("quote must be a mapping")
    params = row.trigger_params or {}
    try:
        return trigger_rules.Quote(
            session=str(raw.get("session", params.get("session"))),
            venue=str(raw.get("venue", params.get("venue"))),
            observed_at=_time(raw["observed_at"]) if "observed_at" in raw else now,
            best_bid=_decimal(raw.get("best_bid")),
            best_ask=_decimal(raw.get("best_ask")),
            bid_depth=_decimal(raw.get("bid_depth")),
        )
    except (TypeError, ValueError) as exc:
        raise ReplayInputError(f"unreadable quote: {exc!r}") from exc


def _child(
    world: DryWorld, issued: IssueResult, request: IssueRequest, now: datetime
) -> SubmitChild | None:
    """The order Fillwire would send for an issued intent, or ``None`` if none fires.

    A buy goes at the intent's limit. A reduce goes at the price the plan's own
    trigger rule gives (a resting take-profit at the target): the price the issuer
    computed, or, for an intent that already existed, the same rule applied again.
    """
    if issued.snapshot.level_plan_side != REDUCE_SIDE:
        return trigger_child(issued.snapshot)
    price = issued.order_price
    if price is None:
        row = world.rows[request.plan_id]
        try:
            parsed = check_reduce_row(row, now=now)
            price = decide_order_price(
                row,
                parsed,
                delivery=request.delivery or "",
                leg=request.leg or "",
                quote=request.quote,
                now=now,
            )
        except LevelPlanRefused:
            return None
    return trigger_child(issued.snapshot, price=price)


# --- the replay ---------------------------------------------------------------------


def _outcome(outcome: GatewayOutcome) -> dict[str, Any]:
    return {
        "status": outcome.status,
        "reason": outcome.reason,
        "replayed": outcome.replayed,
        "broker_order_id": outcome.broker_order_id,
    }


async def replay(
    response: Mapping[str, Any],
    events: Sequence[Mapping[str, Any]],
    *,
    account_ref: str,
    now: datetime,
    use_real_calendar: bool = False,
    cash_krw: int = DEFAULT_CASH_KRW,
) -> dict[str, Any]:
    """Run ``events`` against the plans of a ``level-plans/v2`` response."""
    plans = response.get("plans")
    if not isinstance(plans, list) or not plans:
        raise ReplayInputError("the response has no plans[]")
    world = DryWorld(
        [plan_from_api(p, response) for p in plans], now=now, cash_krw=cash_krw
    )
    for plan in plans:
        record = ((plan.get("held") or {}).get("quantity")) or {}
        if record.get("held") is not None:
            held = int(Decimal(str(record["held"])))
            reserved = int(Decimal(str(record.get("reserved_sell") or 0)))
            world.held[int(plan["plan_id"])] = (held, max(held - reserved, 0))
    funding = Funding(cash=_DryCash(world), lock=_DryLock())
    close = krx_session_close if use_real_calendar else _all_open
    steps: list[dict[str, Any]] = []

    async def cancel(child: CancelChild) -> GatewayOutcome:
        return await world.gateway.handle(child, confirm=True)

    for index, event in enumerate(events):
        kind = event.get("do")
        if kind not in EVENT_KINDS:
            raise ReplayInputError(f"event {index}: unknown 'do' {kind!r}")
        step: dict[str, Any] = {"index": index, "do": kind}
        if kind == "reconnect":
            world.gateway = world.new_gateway()
        elif kind == "restate":
            source = world.rows.get(int(event.get("from_plan_id", -1)))
            if source is None:
                raise ReplayInputError(f"event {index}: restate needs from_plan_id")
            row = replace(
                source, plan_id=max(world.rows) + 1, batch_id=source.batch_id + 1
            )
            world.rows[row.plan_id] = row
            step.update(plan_id=row.plan_id, plan_version=row.plan_version)
        elif kind == "publish":
            source = world.rows.get(int(event.get("from_plan_id", -1)))
            if source is None:
                raise ReplayInputError(f"event {index}: publish needs from_plan_id")
            overrides = event.get("plan") or {}
            row = replace(
                source,
                plan_id=max(world.rows) + 1,
                plan_version=(world.latest(source.symbol) or 0) + 1,
                **overrides,
            )
            world.rows[row.plan_id] = row
            step.update(plan_id=row.plan_id, plan_version=row.plan_version)
        elif kind == "settle":
            plan_id = int(event.get("plan_id", -1))
            leg = event.get("leg")
            for key, intent in list(world.store.intents.items()):
                if intent.level_plan_id != plan_id:
                    continue
                if leg is not None and intent.level_plan_leg != leg:
                    continue
                for child in world.store.of(key):
                    if child.action == "submit" and child.broker_order_id:
                        world.ledger.settled[child.idempotency_key] = int(
                            event.get("filled", 0)
                        )
            step["plan_id"] = plan_id
        elif kind == "cash":
            world.cash_krw = int(event.get("krw", -1))
            if world.cash_krw < 0:
                raise ReplayInputError(f"event {index}: cash needs krw >= 0")
            step["krw"] = world.cash_krw
        else:  # trigger or trigger_batch
            if kind == "trigger":
                plan_ids = [int(event.get("plan_id", -1))]
                step.update(plan_id=plan_ids[0], event_id=event.get("event_id"))
            else:
                plan_ids = [int(p) for p in event.get("plan_ids") or []]
                if not plan_ids:
                    raise ReplayInputError(
                        f"event {index}: trigger_batch needs plan_ids"
                    )
                step.update(plan_ids=plan_ids, event_id=event.get("event_id"))
            entries = await issue_level_plan_intents(
                world,
                world,
                world.store,
                requests=[
                    _request(world, event, plan_id, account_ref) for plan_id in plan_ids
                ],
                now=now,
                funding=funding,
                cancel=cancel,
                session_close=close,
                session_open=_opens_at_nine,
            )
            results = []
            for plan_id, entry in zip(plan_ids, entries, strict=True):
                item: dict[str, Any] = {"plan_id": plan_id}
                if entry.refusal is not None:
                    item["issue"] = {
                        "refused": entry.refusal.code,
                        "detail": _jsonable(entry.refusal.detail),
                    }
                else:
                    issued = entry.result
                    assert isinstance(issued, IssueResult)
                    item["issue"] = {
                        "intent_id": str(issued.intent_id),
                        "created": issued.created,
                    }
                    child = _child(world, issued, entry.request, now)
                    if child is None:
                        item["issue"]["child"] = "not_fired"
                    else:
                        item["child_key"] = child.idempotency_key
                        item["child"] = {
                            "quantity": child.quantity,
                            "limit_price_krw": child.limit_price_krw,
                        }
                        item["gateway"] = _outcome(
                            await world.gateway.handle(child, confirm=True)
                        )
                results.append(item)
            if kind == "trigger":
                step.update({k: v for k, v in results[0].items() if k != "plan_id"})
            else:
                step["plans"] = results
        steps.append(step)

    return {
        "dry_run": True,
        "sends": dict(world.forwarder.sends),
        "steps": steps,
        "journal": [
            {
                "idempotency_key": child.idempotency_key,
                "action": child.action,
                "state": child.state.value,
                "refusal_reason": child.refusal_reason,
            }
            for child in world.store.children
        ],
        "intents": len(world.store.intents),
    }


def _jsonable(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, (UUID, Decimal, datetime, date)):
        return str(value)
    return value


def default_events(response: Mapping[str, Any]) -> list[dict[str, Any]]:
    """A trigger delivered twice, a reconnect replay, a restated row, a newer version.

    The first plan of the response that can trade is the subject.
    """
    plans = [p for p in response.get("plans", []) if p.get("state") == "active"]
    if not plans:
        raise ReplayInputError("the response has no active plan to replay")
    plan_id = int(plans[0]["plan_id"])
    if plans[0].get("side") == REDUCE_SIDE:
        return _default_reduce_events(plans[0])
    restated_id = max(int(p["plan_id"]) for p in response["plans"]) + 1
    return [
        {"do": "trigger", "plan_id": plan_id, "event_id": "evt-1"},
        {"do": "trigger", "plan_id": plan_id, "event_id": "evt-1"},
        {"do": "reconnect"},
        {"do": "trigger", "plan_id": plan_id, "event_id": "evt-1"},
        {"do": "restate", "from_plan_id": plan_id},
        {"do": "trigger", "plan_id": restated_id, "event_id": "evt-1"},
        {"do": "publish", "from_plan_id": plan_id},
        {"do": "trigger", "plan_id": plan_id, "event_id": "evt-2"},
    ]


def _default_reduce_events(plan: Mapping[str, Any]) -> list[dict[str, Any]]:
    """A reduce row: the resting take-profit delivered twice and again after a reconnect
    (one order), then the same version delivered the other way (refused), then the
    take-profit as a trigger (refused for the same reason). The stop leg is not in the
    default sequence: it cancels the resting order first, which needs ``settle``.
    """
    plan_id = int(plan["plan_id"])
    params = (plan.get("trigger") or {}).get("params") or {}
    target = params.get("target_price")
    depth = params.get("min_bid_depth")
    fired = {"best_bid": target, "bid_depth": depth}
    return [
        {
            "do": "trigger",
            "plan_id": plan_id,
            "delivery": "pre_submit",
            "leg": "target",
            "event_id": "evt-1",
        },
        {
            "do": "trigger",
            "plan_id": plan_id,
            "delivery": "pre_submit",
            "leg": "target",
            "event_id": "evt-1",
        },
        {"do": "reconnect"},
        {
            "do": "trigger",
            "plan_id": plan_id,
            "delivery": "pre_submit",
            "leg": "target",
            "event_id": "evt-1",
        },
        {
            "do": "trigger",
            "plan_id": plan_id,
            "delivery": "trigger",
            "leg": "target",
            "quote": fired,
            "event_id": "evt-2",
        },
    ]


__all__ = [
    "DryWorld",
    "ReplayInputError",
    "cancel_key",
    "default_events",
    "plan_from_api",
    "replay",
]
