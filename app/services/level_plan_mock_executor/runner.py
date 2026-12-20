"""One executor run: read plans, reconcile the journal, decide, act (hk 8211).

Every order goes through ``MockStrategyRecorder`` (the only writer of
``review.mock_strategy_orders``): record the planned leg, win the committed
``planned -> sending`` CAS, send once, then journal the venue's evidence. A
``sending``/``uncertain`` leg is resolved by lookup only and is never resent.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from app.core.binance_demo_lifecycle import binance_demo_buys_enabled
from app.services.brokers.alpaca.exceptions import AlpacaPaperOrderNotFound
from app.services.brokers.binance.demo.errors import BinanceDemoOrderNotFound
from app.services.level_plan_mock_executor import core
from app.services.level_plan_mock_executor.adapter import VenueAdapter, VenueRules
from app.services.level_plan_mock_executor.constants import (
    ABORT_STATUS_CODES,
    ARMS,
    ENTRY_STYLES,
    FULL_SCORE,
    LOCKED_LIMITS,
    PLAN_ACCOUNT_KIS_MOCK,
    PLAN_MARKET_BINANCE,
    PLAN_MARKET_KR,
    PLAN_MARKET_US,
    PRICE_ONLY,
    VENUE_ALPACA_PAPER,
    VENUE_BINANCE_SPOT_DEMO,
    VENUE_KIS_MOCK,
    assert_limits_locked,
    require_executor_enabled,
)
from app.services.level_plan_mock_executor.journal import (
    StopCooldownUnknown,
    build_episodes,
    client_order_id,
    is_executor_leg,
    leg_intent,
    stop_cooldown_until,
    strategy_for,
    validate_arm,
)
from app.services.level_plan_mock_executor.kis_adapter import (
    STALE_BASIS,
    KisMockFinalFillUnproven,
    KisMockOrderNotFound,
)
from app.services.level_plan_mock_executor.ranking import price_only_ranks
from app.services.mock_strategy.crypto_orders import BelowVenueMinimum

MAX_PASSES = 3
OPEN_STATES = frozenset(
    {"planned", "sending", "uncertain", "accepted", "partially_filled"}
)

PlanReader = Callable[[], Awaitable["dict | None"]]


#: Per venue, the lookup error that means "the venue has no such client order id".
NOT_FOUND_ERRORS: dict[str, tuple[type[Exception], ...]] = {
    VENUE_BINANCE_SPOT_DEMO: (BinanceDemoOrderNotFound,),
    VENUE_ALPACA_PAPER: (AlpacaPaperOrderNotFound,),
    VENUE_KIS_MOCK: (KisMockOrderNotFound,),
}


def abort_status(exc: BaseException) -> int | None:
    """A control-level HTTP status (401/403/418/429) carried by ``exc``, if any.

    ``httpx`` errors carry it on the response, Alpaca request errors on
    ``status_code``.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
    else:
        code = getattr(exc, "status_code", None)
    return code if code in ABORT_STATUS_CODES else None


class RunAborted(RuntimeError):
    """A control-level venue failure; the run stops and journaled state stands."""


def plan_views(payload: dict | None) -> list[core.PlanView]:
    """Plans of one ``level-plans/v2`` batch payload as core views."""
    if payload is None:
        return []
    views = []
    for row in payload["plans"]:
        trigger = row.get("trigger") or {}
        order_price = row.get("order_price") or {}
        expiry = row.get("expiry")

        def dec(value: Any) -> Decimal | None:
            return None if value is None else Decimal(str(value))

        views.append(
            core.PlanView(
                plan_id=int(row["plan_id"]),
                batch_id=row.get("batch_id"),
                scoring_run_id=row.get("scoring_run_id"),
                market=payload["market"],
                symbol=row["symbol"],
                version=int(row["plan_version"]),
                rule_version=row.get("rule_version") or payload["rules_version"],
                state=row["state"],
                side=row.get("side") or "buy",
                account_type=row.get("account_type"),
                session=row.get("session"),
                venue=row.get("venue"),
                trigger_kind=trigger.get("kind"),
                trigger_params=trigger.get("params"),
                price_method=order_price.get("method"),
                price_lower=dec(order_price.get("lower_bound")),
                price_upper=dec(order_price.get("upper_bound")),
                quantity=dec(row.get("quantity")),
                target_price=dec(row.get("sell_target_price")),
                stop_price=dec(row.get("stop_price")),
                invalidation_price=dec(row.get("invalidation_price")),
                expiry=None if expiry is None else datetime.fromisoformat(expiry),
                mock_only=bool(row.get("mock_only")),
                scoring_rank=row.get("scoring_rank"),
            )
        )
    return views


async def _read_plans(market: str) -> dict | None:
    from app.core.db import AsyncSessionLocal
    from app.services.level_plans.service import read_current_v2

    async with AsyncSessionLocal() as session:
        return await read_current_v2(session, market)


KST = ZoneInfo("Asia/Seoul")
#: A cancel the service refused is retried this many times per leg per KST day
#: (outside a stop-triggered cancel, which is never suppressed).
MAX_FAILED_CANCELS_PER_DAY = 3


def _failed_cancels(marker: str | None, day_key: str) -> int:
    """Failed cancel attempts journaled for ``day_key`` (``<date>:<fill>``)."""
    if not marker or not marker.startswith(day_key + ":"):
        return 0
    try:
        return int(marker.rsplit(":", 1)[1])
    except ValueError:
        return 0


async def read_price_ranks(payload: dict | None) -> dict[str, int] | None:
    """Read the exact scoring run referenced by the batch."""
    if payload is None or payload.get("scoring_run_id") is None:
        return None
    from app.core.db import AsyncSessionLocal
    from app.services.level_plans.readers import scoring_run

    async with AsyncSessionLocal() as session:
        run = await scoring_run(
            session, market=payload["market"], run_id=payload["scoring_run_id"]
        )
    return None if run is None else price_only_ranks(run["payload"] or {})


async def read_binance_plans() -> dict | None:
    """Latest ``binance`` level-plan batch (read-only)."""
    return await _read_plans(PLAN_MARKET_BINANCE)


async def read_us_plans() -> dict | None:
    """Latest ``us`` level-plan batch (read-only); ``us_day`` is never read."""
    return await _read_plans(PLAN_MARKET_US)


async def read_kis_mock_plans() -> dict | None:
    """Latest ``kr`` plan batch built for the KIS mock account (read-only)."""
    from app.core.db import AsyncSessionLocal
    from app.services.level_plans.service import read_account_v2

    async with AsyncSessionLocal() as session:
        return await read_account_v2(session, PLAN_MARKET_KR, PLAN_ACCOUNT_KIS_MOCK)


def _leg_status(evidence: Any) -> str:
    if evidence.terminal:
        if evidence.filled_qty:
            return "filled"
        return "rejected" if evidence.status == "REJECTED" else "canceled"
    return "partially_filled" if evidence.filled_qty else "accepted"


@dataclass
class RunReport:
    mode: str
    plans_read: int = 0
    batch_id: int | None = None
    entries_started: int = 0
    decisions: list[dict] = field(default_factory=list)
    errors: list[dict] = field(default_factory=list)
    #: Typed no-POST refusals of the pre-claim send check, counted by closed reason.
    preflight_refusals: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "mode": self.mode,
            "batch_id": self.batch_id,
            "plans_read": self.plans_read,
            "entries_started": self.entries_started,
            "decisions": self.decisions,
            "errors": self.errors,
            "preflight_refusals": dict(sorted(self.preflight_refusals.items())),
        }


@dataclass
class _JournalSnapshot:
    rows: list | None


class Executor:
    def __init__(
        self,
        *,
        adapter: VenueAdapter,
        recorder: Any,
        read_plans: PlanReader,
        confirm: bool,
        dry_run: bool,
        clock: Callable[[], datetime] | None = None,
        arm: str | None = None,
        manage_only: bool = False,
    ):
        if dry_run == bool(confirm):
            raise ValueError("exactly one of dry-run and confirm")
        self.arm = validate_arm(arm)
        self._bind_account = bool(getattr(adapter, "bind_account_to_client_id", False))
        self.adapter, self.recorder, self.read_plans = adapter, recorder, read_plans
        self.confirm, self.dry_run = confirm, dry_run
        #: Reconcile and cancel only (no new order): the pass after the venue's
        #: session closed still resolves journal rows and expiry cancels.
        self.manage_only = manage_only
        self._clock = clock or (lambda: datetime.now(UTC))
        self.report = RunReport(mode="dry_run" if dry_run else "confirm")
        self._rules: dict[str, VenueRules] = {}
        self._journal_snapshot: _JournalSnapshot | None = None
        self._unrecorded_stop_fills: dict[str, tuple[str, str]] = {}
        #: Per-order entry cap in the plan's quote currency (A KRW venue states
        #: its own cap; every other venue keeps the locked USDT figure).
        self._notional_cap = getattr(
            adapter, "max_entry_notional", LOCKED_LIMITS["max_order_notional_usdt"]
        )

    # ----- plumbing -----------------------------------------------------
    def _now(self) -> datetime:
        return self._clock()

    def _cid(self, plan: core.PlanView, leg: str, seq: int) -> str:
        return client_order_id(
            self.adapter.venue,
            plan.plan_id,
            plan.version,
            leg,
            seq,
            self.arm,
            self.adapter.account_ref if self._bind_account else None,
        )

    async def _venue_rules(self, symbol: str) -> VenueRules:
        if symbol not in self._rules:
            self._rules[symbol] = await self.adapter.rules(symbol)
        return self._rules[symbol]

    def _note(self, plan: core.PlanView, leg: str, kind: str, **fields: Any) -> dict:
        record = {
            "symbol": plan.symbol,
            "plan_version": plan.version,
            "plan_id": plan.plan_id,
            "leg": leg,
            "decision": kind,
            **{k: (str(v) if isinstance(v, Decimal) else v) for k, v in fields.items()},
        }
        self.report.decisions.append(record)
        return record

    async def _journal_rows(self) -> list:
        snapshot = self._journal_snapshot
        if snapshot is not None and snapshot.rows is not None:
            return snapshot.rows
        try:
            rows = await self.recorder.list_orders(
                venue=self.adapter.venue, account_ref=self.adapter.account_ref
            )
        except Exception as exc:
            raise StopCooldownUnknown from exc
        if snapshot is not None:
            snapshot.rows = rows
        return rows

    async def _entry_cooldown(
        self, plan: core.PlanView, rows: list, *, superseded: bool
    ) -> datetime | None:
        strategy = strategy_for(self.adapter.venue, plan, self.arm)
        if (strategy, plan.symbol) in self._unrecorded_stop_fills.values():
            raise StopCooldownUnknown
        scope = {
            "venue": self.adapter.venue,
            "account_ref": self.adapter.account_ref,
            "strategy_id": strategy,
            "symbol": plan.symbol,
        }
        until = stop_cooldown_until(rows, **scope)
        now = self._now()
        if (
            self.dry_run
            or until is None
            or now >= until
            or core.entry_precheck(plan, now, superseded) is not None
        ):
            return until
        # Exits have already reconciled. Refresh stopped older plans only when
        # their observation-based timestamp can still block this entry.
        for (symbol, version), episode in build_episodes(rows, self.arm).items():
            if (
                symbol == plan.symbol
                and version < plan.version
                and strategy_for(self.adapter.venue, episode.plan, self.arm) == strategy
            ):
                await self._refresh_stop_times(episode)
        return stop_cooldown_until(await self._journal_rows(), **scope)

    def _note_cooldown(self, plan: core.PlanView, decision: core.Decision) -> None:
        until = decision.stop_cooldown_until
        assert until is not None
        self._note(
            plan,
            "entry",
            "hold",
            reason=decision.reason,
            stop_cooldown_until=until.isoformat(),
        )

    def _note_unknown_cooldown(
        self, plans: list[core.PlanView], exc: StopCooldownUnknown
    ) -> None:
        self.report.errors.append({"error_class": type(exc.__cause__ or exc).__name__})
        if not self.manage_only:
            for plan in plans:
                self._note(plan, "entry", "hold", reason="stop_cooldown_unknown")

    def _journal_changed(self) -> None:
        if self._journal_snapshot is not None:
            self._journal_snapshot.rows = None

    async def _update_journal(self, cid: str, **outcome: Any) -> None:
        await self.recorder.update(cid, **outcome)
        self._journal_changed()

    async def _episodes(self) -> dict[tuple[str, int], core.Episode]:
        return build_episodes(await self._journal_rows(), self.arm)

    async def _quote(self, symbol: str) -> Any:
        try:
            return await self.adapter.quote(symbol)
        except Exception as exc:
            code = abort_status(exc)
            if code is not None:
                raise RunAborted(f"quote_http_{code}") from exc
            return None

    # ----- run ----------------------------------------------------------
    async def run(self) -> dict:
        require_executor_enabled()
        assert_limits_locked()
        async with self._account_scope():
            batch = await self.read_plans()
            ranks = await read_price_ranks(batch) if self.arm == PRICE_ONLY else None
            await _run_book([self], batch, ranks)
        return self.report.as_dict()

    def _account_scope(self):
        if self.dry_run:
            return nullcontext()
        return self.recorder.account_lock(
            venue=self.adapter.venue, account_ref=self.adapter.account_ref
        )

    def _legacy_books(
        self,
        rows: list,
    ) -> list[Executor]:
        """Discover historical namespaces before scheduling any order actions."""
        binance = self.adapter.venue == VENUE_BINANCE_SPOT_DEMO and self.arm is None
        if not binance and self.arm != FULL_SCORE:
            return []
        # the entry A/B books (hk 8466) are run only by their own mode
        current_labels = {None, *ENTRY_STYLES} if binance else {*ARMS, *ENTRY_STYLES}
        labels = {
            row.meta.get("arm")
            for row in rows
            if is_executor_leg(row) and row.meta.get("arm") not in current_labels
        }
        books = []
        for label in sorted(labels, key=lambda label: label or ""):
            legacy = Executor(
                adapter=self.adapter,
                recorder=self.recorder,
                read_plans=self.read_plans,
                confirm=self.confirm,
                dry_run=self.dry_run,
                clock=self._clock,
                arm=label,
                manage_only=self.manage_only,
            )
            legacy.report = self.report
            books.append(legacy)
        return books

    def _ranked_keys(
        self,
        plans: list[core.PlanView],
        payload: dict | None,
        ranks: dict[str, int] | None,
    ) -> set[tuple[str, int]]:
        run_id = (payload or {}).get("scoring_run_id")
        if run_id is None or (self.arm == PRICE_ONLY and ranks is None):
            return set()
        price_ranks = ranks or {}
        return {
            (plan.symbol, plan.version)
            for plan in plans
            if plan.scoring_run_id == run_id
            and plan.state == "active"
            and plan.side == "buy"
            and (
                price_ranks.get(plan.symbol)
                if self.arm == PRICE_ONLY
                else plan.scoring_rank
            )
            is not None
        }

    def _select(
        self,
        plans: list[core.PlanView],
        payload: dict | None,
        price_ranks: dict[str, int] | None,
    ) -> list[core.PlanView]:
        active = [plan for plan in plans if plan.state == "active"]
        if self.arm not in ARMS:
            return sorted(
                active,
                key=lambda p: (p.scoring_rank is None, p.scoring_rank or 0, p.plan_id),
            )
        run_id = (payload or {}).get("scoring_run_id")
        if run_id is None:
            return []
        ranks = price_ranks or {}
        ranked = [
            (
                ranks.get(plan.symbol) if self.arm == PRICE_ONLY else plan.scoring_rank,
                plan,
            )
            for plan in active
            if plan.side == "buy" and plan.scoring_run_id == run_id
        ]
        ordered = sorted(
            ((rank, plan) for rank, plan in ranked if rank is not None),
            key=lambda pair: (pair[0], pair[1].plan_id),
        )
        return [plan for _, plan in ordered[: LOCKED_LIMITS["max_new_entries_per_run"]]]

    @staticmethod
    def _needs_attention(episode: core.Episode) -> bool:
        return any(leg.status in OPEN_STATES for leg in episode.legs) or (
            episode.position > 0
        )

    def _refreshable_stop(self, leg: core.LegView) -> bool:
        if (
            self.dry_run
            or self.manage_only
            or leg.status != "filled"
            or leg.stop_broker_fill_recorded
            or leg.stop_fill_observed_at is None
        ):
            return False
        try:
            observed = datetime.fromisoformat(leg.stop_fill_observed_at)
            return self._now() < observed + timedelta(
                hours=LOCKED_LIMITS["stop_cooldown_hours"]
            )
        except (TypeError, ValueError, OverflowError):
            return False

    async def _refresh_stop_times(self, episode: core.Episode) -> None:
        for leg in episode.stops:
            if not self._refreshable_stop(leg):
                continue
            try:
                evidence = await self._evidence(episode.plan, leg)
                if (
                    _leg_status(evidence) == leg.status
                    and evidence.filled_qty == leg.filled_qty
                ):
                    await self._save(episode.plan, leg.client_order_id, leg, evidence)
                elif control_status := getattr(
                    evidence, "stop_time_abort_status", None
                ):
                    raise RunAborted(f"stop_fill_time_http_{control_status}")
            except RunAborted:
                raise
            except Exception as exc:
                if code := abort_status(exc):
                    raise RunAborted(f"stop_fill_time_http_{code}") from exc
                self._note_read_error(
                    episode.plan,
                    leg.client_order_id,
                    "stop_fill_time",
                    type(exc).__name__,
                )

    async def _guarded(self, work: Awaitable[bool], plan: core.PlanView) -> bool:
        try:
            return await work
        except RunAborted:
            raise
        except StopCooldownUnknown as exc:
            self._note_unknown_cooldown([plan], exc)
            return False
        except Exception as exc:
            code = abort_status(exc)
            if code is not None:
                # control-level status in any phase (reconcile, rules, ...): stop
                raise RunAborted(f"http_{code}") from exc
            self.report.errors.append(
                {
                    "symbol": plan.symbol,
                    "plan_version": plan.version,
                    "error_class": type(exc).__name__,
                }
            )

            # ----- one episode --------------------------------------------------
            return False

    async def _work(
        self,
        origin: core.PlanView,
        latest: dict[str, int],
        *,
        passes: int = MAX_PASSES,
        defer_target: bool = False,
        entry_refusal: str | None = None,
    ) -> bool:
        key = (origin.symbol, origin.version)
        superseded = latest.get(origin.symbol, origin.version) > origin.version
        for _ in range(passes):
            rows = await self._journal_rows()
            episode = build_episodes(rows, self.arm).get(key) or core.Episode(origin)
            if not self.dry_run:
                await self._reconcile(episode)
                rows = await self._journal_rows()
                episode = build_episodes(rows, self.arm).get(key) or core.Episode(
                    origin
                )
            until = None
            if (
                not self.manage_only
                and entry_refusal is None
                and (episode.entry is None or episode.entry.status == "planned")
            ):
                until = await self._entry_cooldown(
                    episode.plan, rows, superseded=superseded
                )
            quote = None
            if not self.manage_only and (
                episode.entry is not None
                or (
                    core.stop_cooldown_hold(self._now(), until) is None
                    and core.entry_precheck(episode.plan, self._now(), superseded)
                    is None
                )
            ):
                quote = await self._quote(origin.symbol)
            now = self._now()
            entries_left = (
                LOCKED_LIMITS["max_new_entries_per_run"] - self.report.entries_started
            )
            decision = core.decide(
                episode=episode,
                quote=quote,
                now=now,
                superseded=superseded,
                entries_left=entries_left,
                marketable=(
                    self.adapter.venue in (VENUE_ALPACA_PAPER, VENUE_KIS_MOCK)
                    and core.order_style(origin.market, origin.symbol, origin.version)
                    == "marketable"
                ),
                notional_cap=self._notional_cap,
                replace_day_targets=self.adapter.venue == VENUE_KIS_MOCK,
                manage_only=self.manage_only,
                stop_cooldown_until=until,
            )
            if decision.stop_cooldown_until is not None:
                self._note_cooldown(episode.plan, decision)
                return False
            if not decision.actions:
                self._note(episode.plan, "-", "hold", reason=decision.reason)
                return False
            changed = False
            for action in decision.actions:
                if isinstance(action, core.Place):
                    if action.leg == "target" and defer_target:
                        return True
                    if action.leg == "entry" and (entry_refusal or entries_left <= 0):
                        self._note(
                            episode.plan,
                            "entry",
                            "hold",
                            reason=entry_refusal or "entry_budget_exhausted",
                        )
                        continue
                changed |= await self._act(episode, action, decision.reason)
            if self.dry_run or not changed:
                return False
        return False

    # ----- reconcile ----------------------------------------------------
    async def _reconcile(self, episode: core.Episode) -> None:
        rows = None
        for leg in episode.legs:
            if leg.status not in {
                "sending",
                "uncertain",
                "accepted",
                "partially_filled",
            }:
                continue
            try:
                evidence = await self._evidence(episode.plan, leg)
            except KisMockFinalFillUnproven:
                self._note_unproven_kis_fill(episode.plan, leg)
                continue
            except NOT_FOUND_ERRORS[self.adapter.venue]:
                if leg.status in {"sending", "uncertain"}:
                    if self.adapter.venue == VENUE_KIS_MOCK and leg.side == "sell":
                        # never closed for lack of evidence: operator follow-up
                        self._note_unproven_kis_fill(
                            episode.plan, leg, KisMockOrderNotFound
                        )
                    rows = rows or await self._journal_rows()
                    await self._close_absent(leg, rows)
                continue
            await self._save(episode.plan, leg.client_order_id, leg, evidence)
            self._note_stale_close(episode.plan, leg, evidence)

    async def _evidence(self, plan: core.PlanView, leg: core.LegView) -> Any:
        """One leg's venue evidence, journaling what the venue read for it."""
        if leg.leg == "stop" and leg.filled_qty == 0 and not leg.stop_fill_pending:
            self._unrecorded_stop_fills[leg.client_order_id] = (
                strategy_for(self.adapter.venue, plan, self.arm),
                plan.symbol,
            )
            # Commit before the read so a lost outcome write cannot lose the fence.
            await self._update_journal(
                leg.client_order_id, status=leg.status, meta={"stop_fill_pending": True}
            )
        observe = getattr(self.adapter, "observe_journal", None)
        if observe is not None:
            observe(await self._journal_rows())
        try:
            return await self.adapter.evidence(
                symbol=plan.symbol,
                side=leg.side,
                qty=leg.qty,
                price=leg.price,
                client_order_id=leg.client_order_id,
            )
        finally:
            await self._record_daily_read(plan, leg.client_order_id)

    async def _record_daily_read(self, plan: core.PlanView, cid: str) -> None:
        """Append the read's closed record; earlier ones are never overwritten.

        It is audit only: a failed write is reported and never replaces the venue
        outcome or the venue's own error.
        """
        take_error = getattr(self.adapter, "take_read_error", None)
        read_error = None if take_error is None else take_error(cid)
        if read_error is not None:
            self._note_read_error(plan, cid, "daily_read", read_error)
        take = getattr(self.adapter, "take_daily_read", None)
        record = None if take is None else take(cid)
        if record is None:
            return
        try:
            row = next(
                r for r in await self._journal_rows() if r.client_order_id == cid
            )
            reads = row.meta.get("daily_reads", [])
            if record not in reads:
                await self._update_journal(
                    cid, status=row.status, meta={"daily_reads": [*reads, record]}
                )
        except Exception as exc:
            self._note_read_error(plan, cid, "daily_read_record", type(exc).__name__)

    def _note_read_error(
        self, plan: core.PlanView, cid: str, stage: str, error_class: str
    ) -> None:
        error = {
            "symbol": plan.symbol,
            "plan_version": plan.version,
            "client_order_id": cid,
            "stage": stage,
            "error_class": error_class,
        }
        if error not in self.report.errors:
            self.report.errors.append(error)

    def _note_stale_close(
        self, plan: core.PlanView, leg: core.LegView, evidence: Any
    ) -> None:
        if getattr(evidence, "basis", None) == STALE_BASIS:
            if leg.stop_fill_pending and not evidence.filled_qty:
                self._note_unproven_kis_fill(plan, leg)
                return
            self._note(
                plan,
                leg.leg,
                "stale_closed",
                reason=STALE_BASIS,
                client_order_id=leg.client_order_id,
            )

    def _note_unproven_kis_fill(
        self,
        plan: core.PlanView,
        leg: core.LegView,
        reason: type[Exception] = KisMockFinalFillUnproven,
    ) -> None:
        error = {
            "symbol": plan.symbol,
            "plan_version": plan.version,
            "client_order_id": leg.client_order_id,
            "error_class": reason.__name__,
        }
        if error not in self.report.errors:
            self.report.errors.append(error)

    async def _close_absent(self, leg: core.LegView, rows: list) -> None:
        row = next(r for r in rows if r.client_order_id == leg.client_order_id)
        if row.broker_order_id is not None:
            return
        recorded = datetime.fromisoformat(row.meta["recorded_at"])
        others = frozenset(
            str(r.broker_order_id)
            for r in rows
            if r.broker_order_id is not None
            and r.client_order_id != row.client_order_id
            and r.symbol == row.symbol
        )
        if await self.adapter.confirm_absence(
            row, window_start=recorded - timedelta(seconds=60), other_order_ids=others
        ):
            if self.adapter.venue == VENUE_ALPACA_PAPER:
                close = self.recorder.confirm_alpaca_absence
            elif self.adapter.venue == VENUE_BINANCE_SPOT_DEMO:
                close = self.recorder.confirm_binance_spot_absence
            else:
                # The KIS mock venue never proves absence from the journal
                # (``confirm_absence`` is always False), so the leg stays.
                return
            closed = await close(row.client_order_id, account_ref=row.account_ref)
            if closed.meta.get("no_order_proven"):
                self._unrecorded_stop_fills.pop(row.client_order_id, None)
            self._journal_changed()

    async def _save(
        self, plan: core.PlanView, cid: str, leg: core.LegView, evidence: Any
    ) -> None:
        control_status = getattr(evidence, "stop_time_abort_status", None)
        abort = (
            RunAborted(f"stop_fill_time_http_{control_status}")
            if control_status is not None
            else None
        )
        try:
            await self._save_evidence(plan, cid, leg, evidence)
        except Exception as exc:
            if abort is not None:
                raise abort from exc
            raise
        if abort is not None:
            raise abort

    async def _save_evidence(
        self, plan: core.PlanView, cid: str, leg: core.LegView, evidence: Any
    ) -> None:
        if evidence.filled_qty < leg.filled_qty:
            raise ValueError("broker cumulative fill quantity regressed")
        basis = getattr(evidence, "basis", None)
        if leg.stop_fill_pending and not evidence.filled_qty and basis == STALE_BASIS:
            # A stale close cannot disprove a first fill observed before a crash.
            return
        status = _leg_status(evidence)
        stop_meta: dict[str, bool | str] = {}
        if leg.leg == "stop":
            filled_at = getattr(evidence, "first_fill_at", None)
            if filled_at is not None and not leg.stop_broker_fill_recorded:
                stop_meta["filled_at"] = filled_at.isoformat()
            if leg.filled_qty == 0 and (
                not leg.stop_fill_pending
                or evidence.filled_qty > 0
                or evidence.terminal
            ):
                stop_meta["stop_fill_pending"] = False
        if (
            leg.status == status
            and leg.filled_qty == evidence.filled_qty
            and leg.net_qty is not None
            and not stop_meta
        ):
            self._unrecorded_stop_fills.pop(cid, None)
            return  # unchanged evidence: no journal write
        buy = leg.side == "buy"
        observed = self._now()
        if leg.leg == "stop" and evidence.filled_qty > leg.filled_qty:
            # Keep the proven fill visible to later entry decisions if the write fails.
            self._unrecorded_stop_fills[cid] = (
                strategy_for(self.adapter.venue, plan, self.arm),
                plan.symbol,
            )
            if leg.stop_fill_observed_at is not None:
                stop_meta["first_stop_fill_observed_at"] = leg.stop_fill_observed_at
            elif leg.filled_qty == 0:
                stop_meta["first_stop_fill_observed_at"] = observed.isoformat()
        await self._update_journal(
            cid,
            status=status,
            broker_order_id=evidence.broker_order_id,
            opened_at=observed if evidence.filled_qty and leg.leg == "entry" else None,
            entry_price=evidence.price if buy else None,
            exit_price=None if buy else evidence.price,
            meta={
                "filled_qty": str(evidence.filled_qty),
                "net_qty": str(
                    evidence.held_qty
                    if evidence.held_qty is not None
                    else evidence.filled_qty
                ),
                "broker_status": evidence.status,
                "terminal": evidence.terminal,
                **(
                    {"evidence_basis": evidence.basis}
                    if getattr(evidence, "basis", None)
                    else {}
                ),
                **(
                    {"fill_observed_at": observed.isoformat()}
                    if evidence.filled_qty > leg.filled_qty
                    else {}
                ),
                **stop_meta,
            },
        )
        self._unrecorded_stop_fills.pop(cid, None)

    # ----- actions ------------------------------------------------------
    async def _act(self, episode: core.Episode, action: core.Action, why: str) -> bool:
        plan = episode.plan
        if isinstance(action, core.Place):
            if self.manage_only:
                self._note(plan, action.leg, "hold", reason="manage_only")
                return False
            return await self._place(episode, action)
        if isinstance(action, core.Cancel):
            self._note(
                plan,
                action.leg,
                "cancel",
                reason=action.reason,
                executed=not self.dry_run,
            )
            if self.dry_run:
                return False
            return await self._cancel(episode, action)
        self._note(
            plan, action.leg, "retire", reason=action.reason, executed=not self.dry_run
        )
        if self.dry_run:
            return False
        leg = next(
            leg
            for leg in episode.legs
            if leg.leg == action.leg and leg.seq == action.seq
        )
        retired = await self.recorder.retire_planned_exit(
            leg.client_order_id, reason=action.reason
        )
        if retired:
            self._journal_changed()
        return retired

    async def _cancel(self, episode: core.Episode, action: core.Cancel) -> bool:
        plan = episode.plan
        leg = next(
            leg
            for leg in episode.legs
            if leg.leg == action.leg and leg.seq == action.seq
        )
        cid = leg.client_order_id
        if action.reason == "stop" and leg.status != "planned":
            # Persist the stop trigger first: if the cancel or the quote is lost
            # before a stop row exists, the next pass still sees a latched stop.
            await self._update_journal(
                cid, status=leg.status, meta={"stop_cancel": True}
            )
        once = (
            bool(getattr(self.adapter, "cancel_once_per_day", False))
            and leg.status != "planned"
        )
        day_key = f"{self._now().astimezone(KST).date().isoformat()}:{leg.filled_qty}"
        failed = _failed_cancels(leg.cancel_failed, day_key)
        send = True
        if once:
            # One cancel per leg per KST day while the proven fill is unchanged. A
            # marker is journaled only AFTER the cancel service answered, so a
            # transport error or refused gate never spends the day's cancel; a
            # stop-triggered cancel is never suppressed (the stop sell waits on it).
            if leg.cancel_sent == day_key:
                send = False
            elif action.reason != "stop" and failed >= MAX_FAILED_CANCELS_PER_DAY:
                send = False
        outcome: bool | None = None
        try:
            if send:
                outcome = await self.adapter.cancel(
                    symbol=plan.symbol, client_order_id=cid, confirm=self.confirm
                )
        except Exception as exc:
            code = abort_status(exc)
            if code is not None:
                raise RunAborted(f"cancel_http_{code}") from exc
            if not isinstance(exc, httpx.HTTPStatusError):
                raise
            # An already-finished order answers an error; the query below decides.
            outcome = False
        if once and send and outcome is not None:
            marker = (
                {"cancel_sent": day_key}
                if outcome
                else {"cancel_failed": f"{day_key}:{failed + 1}"}
            )
            await self._update_journal(cid, status=leg.status, meta=marker)
        try:
            evidence = await self._evidence(plan, leg)
        except KisMockFinalFillUnproven:
            self._note_unproven_kis_fill(plan, leg)
            return False
        await self._save(plan, cid, leg, evidence)
        self._note_stale_close(plan, leg, evidence)
        return send and outcome is not False

    async def _order_shape(
        self, plan: core.PlanView, action: core.Place
    ) -> tuple[Decimal, Decimal]:
        """Venue-rounded (price, qty); never rounds an order into a worse limit."""
        rules = await self._venue_rules(plan.symbol)
        if action.leg == "target":
            price = rules.price_up(action.price)
        else:
            price = rules.price_down(action.price)
        qty = rules.market.floor(action.qty, price)
        if action.leg == "entry" and qty * price > self._notional_cap:
            raise ValueError("entry notional above locked cap")
        return price, qty

    async def _place(self, episode: core.Episode, action: core.Place) -> bool:
        plan = episode.plan
        if (
            action.leg == "entry"
            and self.adapter.venue == VENUE_BINANCE_SPOT_DEMO
            and binance_demo_buys_enabled()
        ):
            self._note(plan, action.leg, "hold", reason="binance_demo_e1_buys_enabled")
            return False
        cid = next(
            (
                leg.client_order_id
                for leg in episode.legs
                if leg.leg == action.leg and leg.seq == action.seq
            ),
            self._cid(plan, action.leg, action.seq),
        )
        style = self._entry_style(plan, action.leg)
        row = None if self.dry_run else await self.recorder.get(cid)
        try:
            if row is not None and (
                row.account_ref != self.adapter.account_ref
                or row.venue != self.adapter.venue
            ):
                raise ValueError("journal_row_other_account")
            if row is None:
                price, qty = await self._order_shape(plan, action)
            elif self._reprices(style):
                rules = await self._venue_rules(plan.symbol)
                price, qty = rules.price_down(action.price), row.qty
            else:
                price, qty = Decimal(row.meta["limit_price"]), row.qty
            if style == "marketable" and price != action.price:
                raise ValueError("ask_off_tick")
        except BelowVenueMinimum:
            self._note(plan, action.leg, "skip", reason="below_venue_minimum")
            return False
        except ValueError as exc:
            self._note(plan, action.leg, "skip", reason=str(exc))
            return False
        note = {
            "reason": action.reason,
            "side": action.side,
            "price": price,
            "qty": qty,
            "client_order_id": cid,
        }
        if self.dry_run:
            self._note(plan, action.leg, "would_place", **note)
            self.report.entries_started += action.leg == "entry"
            return False
        if row is None:
            row = await self.recorder.record(
                leg_intent(
                    venue=self.adapter.venue,
                    account_ref=self.adapter.account_ref,
                    plan=plan,
                    leg=action.leg,
                    seq=action.seq,
                    side=action.side,
                    qty=qty,
                    price=price,
                    recorded_at=self._now(),
                    arm=self.arm,
                    bind_account=self._bind_account,
                    order_style=style,
                )
            )
            self._journal_changed()
        if row.status != "planned":
            self._note(plan, action.leg, "replayed", **note)
            return False
        refusal = await self._preflight(plan, action.side, qty, price, cid)
        if (
            refusal is None
            and action.leg == "stop"
            and self.adapter.venue == VENUE_KIS_MOCK
        ):
            price, refusal = await self._stop_price(plan, price)
            note["price"] = price
        if refusal is not None:
            counts = self.report.preflight_refusals
            counts[refusal] = counts.get(refusal, 0) + 1
            self._note(
                plan, action.leg, "preflight_refused", **{**note, "reason": refusal}
            )
            return False
        if style is None:
            # The KIS mock stale rule counts sessions from the send, not from the
            # day the leg was first recorded.
            dispatch = {"stop_fill_pending": "true"} if action.leg == "stop" else {}
            if self.adapter.venue == VENUE_KIS_MOCK:
                dispatch["claimed_at"] = self._now().isoformat()
                # A sell's pre-send balance is committed with the send fence, so
                # it is in the journal before the broker is called (hk 9179).
                claim_meta = getattr(self.adapter, "claim_meta", None)
                if claim_meta is not None:
                    dispatch.update(claim_meta(cid))
                if price != Decimal(row.meta["limit_price"]):
                    dispatch["limit_price"] = str(price)
            claimed = await self.recorder.claim(
                cid, **({"entry_dispatch": dispatch} if dispatch else {})
            )
        else:
            claimed = await self.recorder.claim(
                cid,
                comparison_adopted=(
                    self.arm in ARMS and row.strategy_id != f"level_plan.v1.{self.arm}"
                ),
                entry_dispatch={
                    "order_style": style,
                    "limit_price": str(price),
                    "entry_claimed_at": self._now().isoformat(),
                },
            )
        if not claimed:
            self._note(plan, action.leg, "replayed", **note)
            return False
        self._journal_changed()
        self.report.entries_started += action.leg == "entry"
        try:
            check_entry = getattr(self.adapter, "check_entry_after_claim", None)
            if action.leg == "entry" and check_entry is not None:
                await check_entry(plan.symbol)
            evidence = await self.adapter.place_limit(
                symbol=plan.symbol,
                side=action.side,
                qty=qty,
                price=price,
                client_order_id=cid,
                confirm=self.confirm,
                strategy=strategy_for(self.adapter.venue, plan, self.arm),
            )
            leg = core.LegView(
                action.leg, action.seq, cid, "sending", action.side, qty, price
            )
            await self._record_daily_read(plan, cid)
            await self._save(plan, cid, leg, evidence)
        except RunAborted:
            raise
        except BaseException as exc:
            no_post = getattr(self.adapter, "pre_dispatch_refusal_types", ())
            if no_post and isinstance(exc, no_post):
                # Positively proven to have stopped before the POST: closed as a
                # zero-fill no-order leg, never left ambiguous. A later stop attempt
                # gets a fresh indexed id; the committed fence is never reset.
                await self._update_journal(
                    cid,
                    status="rejected",
                    meta={
                        "no_order_proven": True,
                        "broker_terminal": True,
                        "filled_qty": "0",
                        "broker_status": "pre_dispatch_refused",
                        "refusal": str(exc)[:60],
                        **(
                            {"refusal_detail": detail}
                            if (detail := getattr(exc, "detail", None))
                            else {}
                        ),
                    },
                )
                self._note(
                    plan,
                    action.leg,
                    "pre_dispatch_refused",
                    **note,
                    refusal=str(exc)[:60],
                    refusal_detail=getattr(exc, "detail", None),
                )
                # Cooldown: no second attempt in this run; the next scheduled run
                # retries under a fresh indexed id (recoverable, one row per run).
                return False
            # The committed sending fence survives; nothing grants a resend.
            try:
                await self._update_journal(cid, status="uncertain")
                await self._record_daily_read(plan, cid)
            except Exception:
                pass
            self._note(plan, action.leg, "uncertain", **note)
            if not isinstance(exc, Exception):
                raise
            code = abort_status(exc)
            if code is not None:
                raise RunAborted(f"place_http_{code}") from exc
            self.report.errors.append(
                {
                    "symbol": plan.symbol,
                    "plan_version": plan.version,
                    "error_class": type(exc).__name__,
                }
            )
            return True
        self._note(plan, action.leg, "placed", status=_leg_status(evidence), **note)
        return True

    def _entry_style(self, plan: core.PlanView, leg: str) -> str | None:
        """How an entry is priced (journaled as ``order_style``); ``None`` otherwise."""
        if (
            self.adapter.venue not in (VENUE_ALPACA_PAPER, VENUE_KIS_MOCK)
            or leg != "entry"
        ):
            return None
        return core.order_style(plan.market, plan.symbol, plan.version)

    def _reprices(self, style: str | None) -> bool:
        """Whether a never-sent row takes the send-time price, not its own."""
        return style == "marketable"

    async def _preflight_options(self, plan: core.PlanView, side: str) -> dict:
        """Extra inputs of the venue's ``send_preflight`` (none by default)."""
        return {}

    async def _stop_price(
        self, plan: core.PlanView, price: Decimal
    ) -> tuple[Decimal, str | None]:
        """A KIS mock stop's limit from a quote read after the preflight.

        The preflight's balance read can outlast the seconds a quote is good
        for, and a resumed stop's saved limit is older still, so either bid may
        be gone (hk 9179). The limit only goes down; without a fresh bid the
        stop waits.
        """
        rules = await self._venue_rules(plan.symbol)
        quote = await self._quote(plan.symbol)  # the last read before the claim
        if (
            core.quote_problem(quote, plan, self._now()) is not None
            or quote.best_bid is None
        ):
            return price, "stop_waiting_for_fresh_quote"
        return min(price, rules.price_down(quote.best_bid)), None

    async def _preflight(
        self,
        plan: core.PlanView,
        side: str,
        qty: Decimal,
        price: Decimal,
        cid: str = "",
    ) -> str | None:
        """Typed no-POST refusal reason, checked before the send fence is claimed."""
        hook = getattr(self.adapter, "send_preflight", None)
        if hook is not None:
            try:
                options = await self._preflight_options(plan, side)
                return await hook(plan.symbol, side, qty, price, cid, **options)
            except Exception as exc:
                code = abort_status(exc)
                if code is not None:
                    raise RunAborted(f"preflight_http_{code}") from exc
                return f"preflight_unreadable:{type(exc).__name__}"
        try:
            if side == "buy":
                free = await self.adapter.free_balance("USDT")
                if free < qty * price:
                    return "insufficient_quote_balance"
            else:
                free = await self.adapter.free_balance(plan.symbol.removesuffix("USDT"))
                if free < qty:
                    return "insufficient_base_balance"
        except Exception as exc:
            return f"balance_unreadable:{type(exc).__name__}"
        return None


async def run_paired(full: Executor, price: Executor) -> dict:
    """Run both arms from one batch under the shared account lock."""
    require_executor_enabled()
    assert_limits_locked()
    async with full._account_scope():
        batch = await full.read_plans()
        ranks = await read_price_ranks(batch)
        await _run_book([full, price], batch, ranks)
    reports = {instance.arm: instance.report.as_dict() for instance in (full, price)}
    return {
        "batch_id": full.report.batch_id,
        "arm_status": "paired"
        if ranks is not None and (batch or {}).get("scoring_run_id")
        else "scoring_run_unavailable",
        "arms": reports,
        "errors": [
            {"arm": arm, **error}
            for arm, report in reports.items()
            for error in report["errors"]
        ],
    }


async def _run_book(
    arms: list[Executor], batch: dict | None, ranks: dict[str, int] | None
) -> None:
    """Evaluate account-wide entry candidates before releasing same-plan targets."""
    plans = plan_views(batch)
    try:
        rows = await arms[0]._journal_rows()
    except StopCooldownUnknown as exc:
        for book in arms:
            book.report.plans_read = len(plans)
            book.report.batch_id = None if batch is None else batch.get("batch_id")
            book._note_unknown_cooldown(plans, exc)
        return
    retired = arms[0]._legacy_books(rows)
    books = [(book, build_episodes(rows, book.arm)) for book in (*retired, *arms)]
    # A write by any arm invalidates the account view for every arm. Clear
    # it at the tick boundary, including when execution aborts.
    snapshot = _JournalSnapshot(rows)
    for book, _ in books:
        book._journal_snapshot = snapshot
    try:
        await _run_books(arms, retired, books, plans, batch, ranks)
    finally:
        for book, _ in books:
            book._journal_snapshot = None


async def _run_books(
    arms: list[Executor],
    retired: list[Executor],
    books: list[tuple[Executor, dict[tuple[str, int], core.Episode]]],
    plans: list[core.PlanView],
    batch: dict | None,
    ranks: dict[str, int] | None,
) -> None:
    latest = {plan.symbol: plan.version for plan in plans}
    owned = {
        key
        for book, episodes in books
        if book in retired
        for key, episode in episodes.items()
        if any(leg.status != "planned" for leg in episode.legs)
    }
    scoring_available = all(
        book.arm not in ARMS
        or (
            (batch or {}).get("scoring_run_id") is not None
            and (book.arm != PRICE_ONLY or ranks is not None)
        )
        for book in arms
    )

    queue: list[tuple[Executor, core.PlanView]] = []
    manage: list[tuple[Executor, core.PlanView, str]] = []
    for book, episodes in books:
        current = book in arms
        blocked = set() if book.arm == PRICE_ONLY else owned
        ranked = book._ranked_keys(plans, batch, ranks)
        for key, episode in sorted(episodes.items()):
            if not book._needs_attention(episode):
                continue
            resumable = episode.entry is not None and episode.entry.status == "planned"
            reason = "entry_not_queued"
            if not current:
                reason = "legacy_entry_disabled"
            elif key in blocked:
                reason = "legacy_episode_owns_plan"
            elif not scoring_available or (book.arm in ARMS and key not in ranked):
                reason = "scoring_rank_unavailable"
            elif resumable:
                queue.append((book, episode.plan))
                continue
            manage.append((book, episode.plan, reason))
        if current:
            book.report.plans_read = len(plans)
            book.report.batch_id = None if batch is None else batch.get("batch_id")
        if current and scoring_available:
            queue.extend(
                (book, plan)
                for plan in book._select(plans, batch, ranks)
                if (plan.symbol, plan.version) not in blocked | episodes.keys()
            )

    eligible = [
        (
            book,
            plan,
            core.entry_precheck(
                plan, book._now(), latest.get(plan.symbol, plan.version) > plan.version
            )
            is None,
        )
        for book, plan in queue
    ]
    pending = Counter(
        (plan.symbol, plan.version) for _, plan, ready in eligible if ready
    )
    held: dict[tuple[str, int], list[tuple[Executor, core.PlanView]]] = {}

    async def step(book: Executor, plan: core.PlanView, refusal: str | None) -> None:
        key = (plan.symbol, plan.version)
        if await book._guarded(
            book._work(
                plan, latest, entry_refusal=refusal, defer_target=pending[key] > 0
            ),
            plan,
        ):
            held.setdefault(key, []).append((book, plan))

    for book, plan, reason in manage:
        await step(book, plan, reason)
    for book, plan, ready in eligible:
        key = (plan.symbol, plan.version)
        if ready:
            pending[key] -= 1
        await step(book, plan, None)
        if not pending[key]:
            for owner, origin in held.pop(key, ()):
                await step(owner, origin, "entry_not_queued")
