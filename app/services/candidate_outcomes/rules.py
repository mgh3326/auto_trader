"""One closed outcome per scoring candidate (pure, hk 8468).

Order of the questions: is there order evidence tied to the candidate's plan; if
not, is there an active plan, a hold row, or no plan; and for an active plan with
no order, did the price reach the plan's trigger. A touched price is never a
fill. When the stored evidence cannot answer, the outcome is null with a reason.
"""

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Literal
from uuid import UUID

from app.services.candidate_outcomes.models import (
    CandidateClass,
    Evidence,
    Fill,
    FillCost,
    OutcomeReason,
    PlanRef,
    Timestamps,
)
from app.services.candidate_outcomes.records import OrderRecord
from app.services.candidate_scoring.arm_rules import COST_BPS
from app.services.level_plans.outcomes import Minute, OutcomeMarket, OutcomeRow

_ONE_MINUTE = timedelta(minutes=1)
_BPS = Decimal("0.0001")
HOLD_REASON = "long_horizon_hold"
CURRENCY: Mapping[str, str] = {
    "kr": "KRW",
    "kr_nxt": "KRW",
    "us": "USD",
    "upbit": "KRW",
}


@dataclass(frozen=True)
class Candidate:
    """One scoring row of the buy or sell board."""

    scoring_run_id: UUID
    board: str
    symbol: str
    row_kind: str | None
    rank: int | None
    market: OutcomeMarket
    session_date: date
    run_session: str | None
    run_cutoff_at: datetime
    market_event_at: datetime | None = None
    first_received_at: datetime | None = None

    @property
    def side(self) -> str:
        return "sell" if self.board == "sell" else "buy"


@dataclass(frozen=True)
class PlanFact:
    plan_id: int
    batch_id: int
    plan_version: int
    symbol: str
    state: str
    side: str
    account_type: str | None
    #: ``kis_mock`` for the mock-account bundle, ``None`` for the live batch.
    account: str | None
    reason_code: str | None
    mock_only: bool
    valid_until: datetime | None
    buy_limit_price: Decimal | None
    sell_target_price: Decimal | None
    stop_price: Decimal | None
    quantity: Decimal | None
    rule_version: str | None
    rationale_codes: tuple[str, ...]
    scoring_row_kind: str | None
    batch_observed_at: datetime
    batch_cutoff_at: datetime
    #: Every plan row restating the same (market, symbol, plan_version).
    sibling_ids: frozenset[int]

    @property
    def is_hold(self) -> bool:
        return self.side == "reduce" and self.reason_code == HOLD_REASON

    def ref(self) -> PlanRef:
        return PlanRef(
            plan_id=self.plan_id,
            batch_id=self.batch_id,
            plan_version=self.plan_version,
            state=self.state,
            side=self.side,
            account_type=self.account_type,
            account=self.account,
            reason_code=self.reason_code,
            valid_until=self.valid_until,
            buy_limit_price=self.buy_limit_price,
            sell_target_price=self.sell_target_price,
            stop_price=self.stop_price,
            quantity=self.quantity,
        )

    def evidence(self) -> Evidence:
        return Evidence(
            source="level_plan",
            ref=f"level_plans:{self.plan_id}",
            account_class="mock" if self.mock_only else "live",
            state=self.state,
            reason=self.reason_code,
            plan_id=self.plan_id,
        )


@dataclass(frozen=True)
class Touch:
    """Whether stored minutes reached the plan's trigger. Never a fill."""

    status: Literal["touched", "not_touched", "undetermined", "target_before_touch"]
    touched_at: datetime | None = None
    reason: OutcomeReason | None = None


@dataclass(frozen=True)
class Verdict:
    outcome: CandidateClass | None
    final: bool
    reason: OutcomeReason
    evidence: Evidence
    plan: PlanFact | None = None
    #: The records of the one order path the outcome was read from.
    chosen: tuple[OrderRecord, ...] = ()
    order_rows: tuple[Evidence, ...] = field(default_factory=tuple)
    touch: Touch | None = None
    #: Intent decision times of the plan when no order path was reached.
    intent_times: tuple[datetime, ...] = ()


# --------------------------------------------------------------------------
# touch
# --------------------------------------------------------------------------
def _coverage_reason(reason: str | None) -> OutcomeReason:
    if reason == "collection_gap":
        return "collection_gap"
    return "collection_coverage_unproven"


def touch_from_row(row: OutcomeRow) -> Touch:
    """The buy-zone touch of a plan-outcome row (hk 7963 / 7974 rules)."""
    if row.outcome == "target_before_touch":
        return Touch("target_before_touch", reason="target_reached_before_entry")
    if row.touched_at is not None:
        return Touch("touched", row.touched_at)
    if row.outcome == "excluded_unreconciled_close":
        return Touch("undetermined", reason="unreconciled_close")
    if row.outcome == "no_minute_bars":
        return Touch("undetermined", reason="no_minute_bars")
    if row.outcome == "not_touched" or (row.outcome == "pending" and not row.reason):
        return Touch("not_touched")
    return Touch("undetermined", reason=_coverage_reason(row.reason))


def sell_touch(
    plan: PlanFact,
    bars: Iterable[Minute],
    *,
    cutoff_at: datetime,
    evaluated_at: datetime,
    covered_until: datetime | None,
    unreconciled_close: bool = False,
) -> Touch:
    """Did stored minutes reach a reduce plan's target or stop, with proof."""
    if unreconciled_close:
        return Touch("undetermined", reason="unreconciled_close")
    if plan.valid_until is None:
        return Touch("undetermined", reason="no_minute_bars")
    end = min(plan.valid_until, evaluated_at)
    proof_end = None if covered_until is None else min(end, covered_until)
    seen = False
    for bar in bars:
        closed_at = bar.start + _ONE_MINUTE
        if (
            bar.start < cutoff_at
            or closed_at > end
            or bar.received_at > evaluated_at
            or bar.volume <= 0
        ):
            continue
        seen = True
        if proof_end is None or closed_at > proof_end:
            break
        target = plan.sell_target_price
        stop = plan.stop_price
        if (target is not None and bar.high >= target) or (
            stop is not None and bar.low <= stop
        ):
            return Touch("touched", bar.start)
    if not seen:
        return Touch("undetermined", reason="no_minute_bars")
    if covered_until is None:
        return Touch("undetermined", reason="collection_coverage_unproven")
    if covered_until < end.replace(second=0, microsecond=0):
        return Touch("undetermined", reason="collection_gap")
    return Touch("not_touched")


# --------------------------------------------------------------------------
# plans and records of one candidate
# --------------------------------------------------------------------------
def match_plans(candidate: Candidate, plans: Sequence[PlanFact]) -> list[PlanFact]:
    """The run's plan rows that were built from this scoring row."""
    matched = []
    for plan in plans:
        if plan.symbol != candidate.symbol:
            continue
        if candidate.side == "sell":
            if plan.side == "reduce":
                matched.append(plan)
        elif plan.side != "reduce" and (plan.scoring_row_kind or "new_entry") == (
            candidate.row_kind or "new_entry"
        ):
            matched.append(plan)
    return matched


def primary_plan(plans: Sequence[PlanFact]) -> PlanFact | None:
    """Active before hold before watch; the live batch before the mock bundle."""
    if not plans:
        return None
    return min(
        plans,
        key=lambda plan: (
            0 if plan.state == "active" else 1 if plan.is_hold else 2,
            0 if plan.account is None else 1,
            -plan.batch_observed_at.timestamp(),
            -plan.plan_id,
        ),
    )


def candidate_records(
    candidate: Candidate,
    plans: Sequence[PlanFact],
    records: Iterable[OrderRecord],
) -> list[tuple[OrderRecord, PlanFact]]:
    """Order records bound by plan id to the candidate's plan or a restatement.

    Only an order recorded at or after the candidate plan's batch cutoff counts.
    Nothing is matched by symbol or date alone.
    """
    found: dict[str, tuple[OrderRecord, PlanFact]] = {}
    for record in records:
        if record.side != candidate.side:
            continue
        for plan in plans:
            if record.plan_id not in plan.sibling_ids:
                continue
            if record.at is not None and record.at < plan.batch_cutoff_at:
                continue
            if record.ref not in found or record.plan_id == plan.plan_id:
                found[record.ref] = (record, plan)
    return [found[ref] for ref in sorted(found)]


def record_evidence(record: OrderRecord) -> Evidence:
    return Evidence(
        source=record.source,
        ref=record.ref,
        account_class=record.account_class,
        path=record.path,
        state=record.state,
        reason=record.reason,
        plan_id=record.plan_id,
    )


# --------------------------------------------------------------------------
# classification
# --------------------------------------------------------------------------
_RANK = {"filled": 5, "partially_filled": 4, None: 3, "unfilled": 2, "order_refused": 1}


def _order_quantity(records: Sequence[OrderRecord]) -> Decimal | None:
    # Later attempts of one path carry the remainder, so the target is the
    # largest order of the path, not the sum of its orders.
    sizes = [r.order_qty for r in records if r.sent and r.order_qty is not None]
    return max(sizes) if sizes else None


def _filled_quantity(records: Sequence[OrderRecord]) -> Decimal:
    return sum((r.filled_qty for r in records if r.sent and r.filled_qty), Decimal(0))


def _latest(records: Sequence[OrderRecord]) -> OrderRecord:
    return max(records, key=lambda r: (r.at is not None, r.at, r.ref))


def _path_verdict(
    records: Sequence[OrderRecord], expired: bool
) -> tuple[CandidateClass | None, bool, OutcomeReason, OrderRecord]:
    sent = [r for r in records if r.sent]
    if not sent:
        refused = _latest([r for r in records if r.refused])
        reason = refused.refusal or "refused_before_send"
        return "order_refused", expired, reason, refused
    quantity = _filled_quantity(sent)
    size = _order_quantity(sent)
    filled = [r for r in sent if r.filled_qty]
    unproven = [r for r in sent if r.filled_qty is None]
    if quantity > 0 and size is not None and quantity >= size:
        return "filled", True, "full_quantity", filled[0]
    if unproven or (quantity > 0 and size is None):
        return None, False, "fill_quantity_unproven", (unproven or filled)[0]
    working = [r for r in sent if not r.terminal]
    if quantity > 0:
        reason = "order_working" if working else "order_closed"
        return "partially_filled", not working, reason, filled[0]
    if any(r.unresolved for r in sent):
        reason = "send_unresolved"
    else:
        reason = "order_working" if working else "order_closed_unfilled"
    return "unfilled", not working, reason, _latest(sent)


def classify(
    candidate: Candidate,
    plans: Sequence[PlanFact],
    records: Iterable[OrderRecord],
    touches: Mapping[int, Touch],
    *,
    batch_exists: bool,
    symbol_planned: bool,
    sources_ok: bool,
    evaluated_at: datetime,
) -> Verdict:
    """The one outcome of a candidate.

    ``plans`` are the matched plan rows; ``symbol_planned`` says a batch of this
    run holds a row for the symbol built from another scoring row.
    ``sources_ok`` is false when any order or fill source could not be read: only
    a proven full fill survives that.
    """
    pairs = candidate_records(candidate, plans, records)
    order_rows = tuple(record_evidence(record) for record, _ in pairs)
    reached = [(r, p) for r, p in pairs if r.sent or r.refused]
    selected = [pair for pair in reached if pair[0].account_class == "live"] or reached
    if selected:
        paths: dict[str, list[tuple[OrderRecord, PlanFact]]] = {}
        for record, plan in selected:
            paths.setdefault(record.path, []).append((record, plan))
        judged = []
        for path in sorted(paths):
            group = [record for record, _ in paths[path]]
            plan = paths[path][0][1]
            expired = plan.valid_until is not None and evaluated_at >= plan.valid_until
            judged.append((_path_verdict(group, expired), group, dict(paths[path])))
        (outcome, final, reason, proof), group, plan_of = max(
            judged,
            key=lambda item: (_RANK[item[0][0]], not item[0][3].secondary),
        )
        if not sources_ok and outcome != "filled":
            outcome, final, reason = None, False, "order_evidence_unavailable"
        return Verdict(
            outcome,
            final,
            reason,
            record_evidence(proof),
            plan=plan_of[proof],
            chosen=tuple(group),
            order_rows=order_rows,
        )

    run_evidence = Evidence(
        source="scoring_run",
        ref=f"candidate_scoring_runs:{candidate.scoring_run_id}",
    )
    plan = primary_plan(plans)
    if plan is None:
        if not batch_exists:
            reason = "no_plan_batch"
        elif candidate.rank is None and candidate.board == "buy":
            reason = "scoring_row_unranked"
        elif symbol_planned:
            reason = "plan_built_from_other_row"
        else:
            reason = "not_selected_for_plan"
        return Verdict(
            "no_plan", batch_exists, reason, run_evidence, order_rows=order_rows
        )
    intent_times = tuple(
        record.decided_at
        for record, bound in pairs
        if record.decided_at is not None and bound.plan_id == plan.plan_id
    )
    common = {"plan": plan, "order_rows": order_rows, "intent_times": intent_times}
    if plan.state != "active":
        if plan.is_hold:
            return Verdict("held", True, "hold_decision", plan.evidence(), **common)
        return Verdict("no_plan", True, "plan_watch", plan.evidence(), **common)
    if not sources_ok:
        return Verdict(
            None, False, "order_evidence_unavailable", plan.evidence(), **common
        )
    expired = plan.valid_until is not None and evaluated_at >= plan.valid_until
    touch = touches.get(plan.plan_id) or Touch("undetermined", reason="no_minute_bars")
    common["touch"] = touch
    if touch.status == "touched":
        return Verdict(
            "unfilled", expired, "touched_without_order", plan.evidence(), **common
        )
    if touch.status == "not_touched":
        reason = "window_expired" if expired else "window_open"
        return Verdict("condition_not_met", expired, reason, plan.evidence(), **common)
    if touch.status == "target_before_touch":
        return Verdict(
            "condition_not_met",
            True,
            "target_reached_before_entry",
            plan.evidence(),
            **common,
        )
    return Verdict(None, False, touch.reason, plan.evidence(), **common)


# --------------------------------------------------------------------------
# fill and timestamps
# --------------------------------------------------------------------------
@dataclass(frozen=True)
class FillFacts:
    block: Fill
    at: datetime | None
    basis: str | None

    @property
    def measured_from(self) -> datetime | None:
        """The instant returns are measured from; an order time is not one."""
        return None if self.basis == "broker_order_time" else self.at


def fill_facts(candidate: Candidate, verdict: Verdict) -> FillFacts | None:
    """The proven fill of a verdict's order path, ``None`` when nothing filled."""
    filled = [r for r in verdict.chosen if r.sent and r.filled_qty]
    if not filled or verdict.plan is None:
        return None
    quantity = _filled_quantity(filled)
    price = None
    if all(r.price is not None for r in filled):
        price = sum((r.filled_qty * r.price for r in filled), Decimal(0)) / quantity
    at = basis = None
    first = filled[0]
    if all(r.fill_at is not None for r in filled):
        first = min(filled, key=lambda r: (r.fill_at, r.ref))
        at, basis = first.fill_at, first.fill_time_basis or "observed_at"
    plan = verdict.plan
    if candidate.side == "buy":
        kind, plan_price = "buy_limit", plan.buy_limit_price
    elif first.leg == "stop":
        kind, plan_price = "sell_stop", plan.stop_price
    else:
        kind, plan_price = "sell_target", plan.sell_target_price
    difference = None
    if price is not None and plan_price:
        difference = ((price - plan_price) / plan_price * 10000).quantize(_BPS)
    currency = CURRENCY[candidate.market]
    if all(r.fee is not None for r in filled):
        cost = FillCost(
            amount=sum((r.fee for r in filled), Decimal(0)),
            currency=currency,
            basis="recorded",
        )
    else:
        # The scoring cost model is a round trip; one fill carries half of it.
        side_bps = COST_BPS["kr" if candidate.market == "kr_nxt" else candidate.market]
        side_bps = side_bps / 2
        cost = FillCost(
            amount=None
            if price is None
            else (price * quantity * side_bps / 10000).quantize(_BPS),
            currency=currency,
            basis="estimated",
            model_bps=side_bps,
        )
    return FillFacts(
        Fill(
            side=candidate.side,
            quantity=quantity,
            order_quantity=_order_quantity(verdict.chosen),
            price=price,
            plan_price=plan_price,
            plan_price_kind=None if plan_price is None else kind,
            fill_vs_plan_bps=difference,
            cost=cost,
        ),
        at,
        basis,
    )


def timestamps(
    candidate: Candidate, verdict: Verdict, fill: FillFacts | None
) -> Timestamps:
    """The five instants, each from its own stored field."""
    missing: dict[str, str] = {}
    if candidate.market_event_at is None:
        missing["market_event_at"] = "no_factor_observation_time"
    if candidate.first_received_at is None:
        missing["first_received_at"] = "no_factor_observation_time"
    decided = basis = None
    intents = [r.decided_at for r in verdict.chosen if r.decided_at is not None]
    intents = intents or list(verdict.intent_times)
    if intents:
        decided, basis = min(intents), "execution_intent"
    elif verdict.plan is not None:
        decided, basis = verdict.plan.batch_observed_at, "level_plan_batch"
    else:
        missing["decided_at"] = "no_plan"
    sent = [r for r in verdict.chosen if r.sent]
    timed = [r for r in sent if r.sent_at is not None]
    first_sent = min(timed, key=lambda r: (r.sent_at, r.ref)) if timed else None
    if first_sent is None:
        missing["order_sent_at"] = "send_time_unrecorded" if sent else "no_order_sent"
    filled_at = None if fill is None else fill.at
    if filled_at is None:
        missing["filled_at"] = "no_fill" if fill is None else "fill_time_unrecorded"
    return Timestamps(
        market_event_at=candidate.market_event_at,
        first_received_at=candidate.first_received_at,
        decided_at=decided,
        decision_basis=basis,
        order_sent_at=None if first_sent is None else first_sent.sent_at,
        order_sent_basis=None if first_sent is None else first_sent.sent_basis,
        filled_at=filled_at,
        fill_time_basis=None if fill is None or filled_at is None else fill.basis,
        missing=missing,
    )
