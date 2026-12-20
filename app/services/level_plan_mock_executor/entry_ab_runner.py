"""One paired entry A/B pass over the Alpaca paper journal (hk 8466).

Each style is its own journal arm (``recovery_cross``, ``bar_retest``), so its
client ids, orders and fills never mix with another book. A style's single entry
is the ``entry`` leg of that arm: its observations live in the leg's
``meta.entry_ab`` while it is unsent, and the one send goes through the same
recorder CAS as every other leg. Targets, stops, expiry and supersede are the
shared executor rules.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any

from app.services.level_plan_mock_executor import core, entry_ab
from app.services.level_plan_mock_executor.alpaca_adapter import ET
from app.services.level_plan_mock_executor.constants import (
    BAR_RETEST,
    ENTRY_AB_SYMBOLS,
    ENTRY_STYLES,
    LOCKED_LIMITS,
    assert_limits_locked,
    require_executor_enabled,
)
from app.services.level_plan_mock_executor.journal import (
    StopCooldownUnknown,
    build_episodes,
    is_executor_leg,
    leg_intent,
)
from app.services.level_plan_mock_executor.runner import (
    Executor,
    RunAborted,
    abort_status,
    plan_views,
)
from app.services.market_events.session_calendar import regular_session_bounds
from app.services.mock_strategy.crypto_orders import BelowVenueMinimum

SESSION_REGULAR = "us_regular"
#: The shared exit pass never starts an entry in these books: only a signal does.
SIGNAL_ONLY = "entry_signal_only"


class EntryStyleBook(Executor):
    """One entry style's own journal arm over the shared account and exits."""

    def __init__(self, *, style: str, **kwargs: Any):
        if style not in ENTRY_STYLES:
            raise ValueError("unknown entry style")
        super().__init__(arm=style, **kwargs)

    def _entry_style(self, plan: core.PlanView, leg: str) -> str | None:
        return self.arm if leg == "entry" else None

    def _reprices(self, style: str | None) -> bool:
        # the signal, not the journaled intent, prices the one send
        return style is not None

    async def _preflight_options(self, plan: core.PlanView, side: str) -> dict:
        if side != "buy":
            return {}
        return {"sibling_targets": await self._sibling_targets(plan.symbol)}

    async def _sibling_targets(self, symbol: str) -> frozenset[str]:
        """Client ids of the other style's journaled target sells of ``symbol``."""
        return frozenset(
            row.client_order_id
            for row in await self._journal_rows()
            if is_executor_leg(row)
            and row.meta.get("arm") in ENTRY_STYLES
            and row.meta.get("arm") != self.arm
            and row.meta["leg"] == "target"
            and row.symbol == symbol
            and row.side == "sell"
        )

    async def stored_line(self, plan: core.PlanView) -> tuple[Decimal, str] | None:
        """The recovery line either style already journaled for this plan version."""
        for row in await self._journal_rows():
            if (
                is_executor_leg(row)
                and row.meta.get("arm") in ENTRY_STYLES
                and row.symbol == plan.symbol
                and row.meta["plan_version"] == plan.version
                and "recovery_line" in row.meta
            ):
                return (
                    Decimal(row.meta["recovery_line"]),
                    row.meta["recovery_line_source"],
                )
        return None

    # ----- entry ----------------------------------------------------------
    def _hold(self, plan: core.PlanView, reason: str) -> bool:
        self._note(plan, "entry", "hold", reason=reason)
        return False

    async def _bars(
        self, symbol: str, start: datetime, end: datetime
    ) -> list[entry_ab.Bar] | None:
        try:
            return await self.adapter.bars_5m(symbol, start=start, end=end)
        except Exception as exc:
            code = abort_status(exc)
            if code is not None:
                raise RunAborted(f"bars_http_{code}") from exc
            return None

    async def _record_entry(
        self, plan: core.PlanView, line: Decimal, source: str, now: datetime
    ) -> Any:
        """Journal the style's one entry as ``planned`` (nothing is sent)."""
        assert plan.price_lower is not None and plan.quantity is not None
        shape = core.Place("entry", 0, "buy", plan.price_lower, plan.quantity, "")
        try:
            price, qty = await self._order_shape(plan, shape)
        except BelowVenueMinimum:
            self._note(plan, "entry", "skip", reason="below_venue_minimum")
            return None
        except ValueError as exc:
            self._note(plan, "entry", "skip", reason=str(exc))
            return None
        return await self.recorder.record(
            leg_intent(
                venue=self.adapter.venue,
                account_ref=self.adapter.account_ref,
                plan=plan,
                leg="entry",
                seq=0,
                side="buy",
                qty=qty,
                price=price,
                recorded_at=now,
                arm=self.arm,
                bind_account=self._bind_account,
                extra_meta={
                    "entry_style": self.arm,
                    "recovery_line": str(line),
                    "recovery_line_source": source,
                },
            )
        )

    async def evaluate_entry(
        self,
        plan: core.PlanView,
        *,
        latest: dict[str, int],
        explicit_line: Decimal | None,
    ) -> bool:
        """One pass of this style for ``plan``; ``True`` when its entry was sent."""
        key = (plan.symbol, plan.version)
        rows = await self._journal_rows()
        episode = build_episodes(rows, self.arm).get(key)
        entry = None if episode is None else episode.entry
        if entry is not None and entry.status != "planned":
            return self._hold(plan, "style_entry_used")
        origin = plan if episode is None else episode.plan
        superseded = latest.get(origin.symbol, origin.version) > origin.version
        until = await self._entry_cooldown(origin, rows, superseded=superseded)
        now = self._now()
        if cooldown := core.stop_cooldown_hold(now, until):
            self._note_cooldown(origin, cooldown)
            return False
        blocked = core.entry_precheck(origin, now, superseded)
        if blocked is not None:
            return self._hold(origin, blocked)
        if (origin.trigger_params or {}).get("session") != SESSION_REGULAR:
            return self._hold(origin, "plan_session_not_regular")
        day = now.astimezone(ET).date()
        session = regular_session_bounds("us", day)
        if session is None:
            return self._hold(origin, "no_regular_session")
        open_, close = session
        if now < open_:
            return self._hold(origin, "before_session_open")
        try:
            line, source = entry_ab.recovery_line(
                origin, await self.stored_line(origin), explicit_line
            )
        except entry_ab.RecoveryLineConflict as exc:
            return self._hold(origin, str(exc))

        row = None if entry is None else await self.recorder.get(entry.client_order_id)
        if row is None and not self.dry_run:
            row = await self._record_entry(origin, line, source, now)
            if row is None:
                return False
        if row is not None and (
            row.account_ref != self.adapter.account_ref
            or row.venue != self.adapter.venue
        ):
            return self._hold(origin, "journal_row_other_account")

        watches = (
            {} if row is None else dict(row.meta.get("entry_ab", {}).get("watches", {}))
        )
        date = day.isoformat()
        if date in watches:
            watch = entry_ab.Watch.from_dict(watches[date])
            entry_ab.resume(watch, now)  # also after the close: gaps are replay
        else:
            watch = entry_ab.open_watch(date, open_, close, now)

        async def save() -> None:
            if row is None or self.dry_run:
                return
            watches[date] = watch.as_dict()
            await self.recorder.record_entry_signal_state(
                row.client_order_id,
                account_ref=row.account_ref,
                state={"watches": watches},
            )

        if now >= close:
            if watch.not_fired is None and not watch.signals:
                # the last bars of the session complete only after its close
                bars = await self._bars(origin.symbol, open_, now)
                if bars is not None:
                    done = entry_ab.completed_bars(bars, watch, now)
                    entry_ab.record_replay(self.arm, watch, line, done)
                    if self.arm == BAR_RETEST:
                        entry_ab.note_closes(watch, line, done)
                entry_ab.close_watch(self.arm, watch, now)
                await save()
            return self._hold(origin, watch.not_fired or "session_closed")

        asked = self._now()
        bars = await self._bars(origin.symbol, open_, asked)
        quote = await self._quote(origin.symbol)
        now = self._now()
        if now >= close:  # the reads crossed the close: nothing may be sent
            await save()
            return self._hold(origin, "session_closed")
        done = []
        if bars is None:
            watch.bar_errors += 1
        else:
            watch.bar_reads += 1
            # complete as of the request: a slow quote read must not turn a
            # still-forming bar of that answer into a closed one
            done = entry_ab.completed_bars(bars, watch, asked)
            entry_ab.record_replay(self.arm, watch, line, done)
        problem = core.quote_problem(quote, origin, now)
        signal = entry_ab.observe(
            self.arm,
            watch,
            plan=origin,
            line=line,
            now=now,
            quote=None if problem else quote,
            bars=done,
        )
        if signal is None:
            await save()
            return self._hold(origin, problem or "waiting_for_signal")

        assert quote is not None
        if quote.best_ask is None:
            refusal = "best_ask_missing"
        else:
            refusal = core.level_refusal(
                origin,
                ask=quote.best_ask,
                bid=quote.best_bid,
                price=signal.limit,
                notional_cap=self._notional_cap,
            )
        if (
            refusal is None
            and self.report.entries_started >= LOCKED_LIMITS["max_new_entries_per_run"]
        ):
            refusal = "entry_budget_exhausted"
        record = signal.record()
        watch.signals.append(record)
        if refusal is not None:
            record["refused"] = refusal
            await save()
            return self._hold(origin, refusal)
        # journaled before the claim: a crash after this never replays the signal
        await save()
        episode = (await self._episodes()).get(key) or core.Episode(origin)
        cid = (
            self._cid(origin, "entry", 0)
            if episode.entry is None
            else episode.entry.client_order_id
        )
        before = len(self.report.decisions)
        assert origin.quantity is not None
        await self._place(
            episode,
            core.Place("entry", 0, "buy", signal.limit, origin.quantity, signal.reason),
        )
        if self.dry_run:
            return False
        if (await self.recorder.get(cid)).status != "planned":
            return True
        # refused before the claim: this signal is spent, a later one may try
        record["refused"] = (
            self.report.decisions[-1]["reason"]
            if len(self.report.decisions) > before
            else "not_sent"
        )
        await save()
        return False

    async def close_watches(self) -> None:
        """Record the closed not-fired reason of every ended session (unsent legs)."""
        if self.dry_run:
            return
        now = self._now()
        for row in await self._journal_rows():
            if not (
                is_executor_leg(row)
                and row.meta.get("arm") == self.arm
                and row.meta["leg"] == "entry"
                and row.status == "planned"
            ):
                continue
            watches = dict(row.meta.get("entry_ab", {}).get("watches", {}))
            changed = False
            for date, raw in list(watches.items()):
                watch = entry_ab.Watch.from_dict(raw)
                if entry_ab.close_watch(self.arm, watch, now):
                    watches[date] = watch.as_dict()
                    changed = True
            if changed:
                await self.recorder.record_entry_signal_state(
                    row.client_order_id,
                    account_ref=row.account_ref,
                    state={"watches": watches},
                )


async def _manage_exits(
    books: Sequence[EntryStyleBook], rows: list, latest: dict[str, int]
) -> None:
    """Reconcile and exit every sent entry of both styles."""
    sent = [
        (book, episode)
        for book in books
        for _, episode in sorted(build_episodes(rows, book.arm).items())
        if episode.entry is not None
        and episode.entry.status != "planned"
        and book._needs_attention(episode)
    ]
    # A still-working entry goes first, so a sibling's resting buy is cancelled
    # before the other style's stop sell could cross it at the broker.
    sent.sort(key=lambda pair: not pair[1].entry.working)
    for book, episode in sent:
        await book._guarded(
            book._work(episode.plan, latest, entry_refusal=SIGNAL_ONLY), episode.plan
        )


async def run_entry_ab(
    books: Sequence[EntryStyleBook], *, lines: Mapping[str, Decimal]
) -> dict:
    """One pass of both entry styles under the shared account lock."""
    require_executor_enabled()
    assert_limits_locked()
    first = books[0]
    async with first._account_scope():
        batch = await first.read_plans()
        plans = plan_views(batch)
        latest = {plan.symbol: plan.version for plan in plans}
        for book in books:
            book.report.plans_read = len(plans)
            book.report.batch_id = None if batch is None else batch.get("batch_id")
        try:
            rows = await first._journal_rows()
        except StopCooldownUnknown as exc:
            rows = None
            for book in books:
                book._note_unknown_cooldown(
                    [plan for plan in plans if plan.symbol in ENTRY_AB_SYMBOLS], exc
                )
        if rows is not None:
            await _manage_exits(books, rows, latest)
        missing, sent = [], []
        for symbol in ENTRY_AB_SYMBOLS:
            plan = next((plan for plan in plans if plan.symbol == symbol), None)
            if plan is None:
                missing.append(symbol)
                continue
            if rows is None:
                continue
            for book in books:
                if await book._guarded(
                    book.evaluate_entry(
                        plan, latest=latest, explicit_line=lines.get(symbol)
                    ),
                    plan,
                ):
                    sent.append((book, plan))
        # sessions no evaluation closed (a superseded version, a missing plan)
        if rows is not None:
            for book in books:
                try:
                    await book.close_watches()
                except StopCooldownUnknown as exc:
                    book._note_unknown_cooldown([], exc)
        # targets only after both styles decided on this pass
        for book, plan in sent:
            await book._guarded(
                book._work(plan, latest, entry_refusal=SIGNAL_ONLY), plan
            )
    return {
        "mode": first.report.mode,
        "batch_id": first.report.batch_id,
        "missing_plans": missing,
        "recovery_line_input": {symbol: str(line) for symbol, line in lines.items()},
        "entry_styles": {book.arm: book.report.as_dict() for book in books},
        "errors": [
            {"entry_style": book.arm, **error}
            for book in books
            for error in book.report.errors
        ],
    }
