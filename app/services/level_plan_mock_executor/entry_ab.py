"""Pure signal rules of the paired entry A/B (hk 8466).

Two entry methods run on the same plan (same symbol, quantity, exit rules and cost
model), each in its own journal arm. This module only decides *when* a style's
single entry fires and at what limit. No database, clock, network or broker.

* ``recovery_cross`` (A): two fresh quotes of one watch show the best ask moving
  from at or below the recovery line to above it. Limit ``min(ask, buy_max)``.
* ``bar_retest`` (B): a 5-minute bar that completes while watching closes above
  the line, and a fresh quote stamped inside the next 5-minute bar has its best
  bid at or above the line. Limit: the plan buy limit.

A *watch* is an unbroken run of passes inside one regular session. A silence
longer than ``MAX_WATCH_GAP`` (a restart, a missed schedule, the account lock held
elsewhere) starts a new watch. Nothing that happened before it starts an order:
it is recorded as ``replay_only``.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Final

from app.services.level_plan_mock_executor.constants import (
    BAR_RETEST,
    ENTRY_STYLES,
    RECOVERY_CROSS,
)
from app.services.level_plan_mock_executor.core import PlanView
from app.services.level_plans import trigger_rules

__all__ = [
    "BAR_LENGTH",
    "BAR_SETTLE",
    "MAX_WATCH_GAP",
    "NOT_FIRED_REASONS",
    "Bar",
    "RecoveryLineConflict",
    "Signal",
    "Watch",
    "close_watch",
    "completed_bars",
    "note_closes",
    "not_fired_reason",
    "observe",
    "open_watch",
    "record_replay",
    "recovery_line",
    "resume",
]

BAR_LENGTH: Final = timedelta(minutes=5)
#: A bar counts as completed this long after its end.
BAR_SETTLE: Final = timedelta(seconds=5)
#: A longer silence between passes is a restart: no signal crosses it.
MAX_WATCH_GAP: Final = timedelta(seconds=150)
#: Closed reasons a style did not fire in a session.
NOT_FIRED_REASONS: Final = (
    "no_cross",
    "no_close_above",
    "no_retest",
    "quote_stale",
    "outside_window",
)

LINE_EXPLICIT: Final = "explicit"
LINE_DEFAULT: Final = "plan_buy_max_price"


@dataclass(frozen=True, slots=True)
class Bar:
    """One 5-minute bar; ``start`` is the left edge of its interval."""

    start: datetime
    high: Decimal
    low: Decimal
    close: Decimal

    @property
    def end(self) -> datetime:
        return self.start + BAR_LENGTH


@dataclass(frozen=True, slots=True)
class Signal:
    """A live entry signal; ``limit`` is the unrounded order price."""

    at: datetime
    limit: Decimal
    reason: str
    bar_end: datetime | None = None

    def record(self) -> dict[str, str]:
        record = {
            "signal_at": self.at.isoformat(),
            "limit": str(self.limit),
            "reason": self.reason,
        }
        if self.bar_end is not None:
            record["bar_end"] = self.bar_end.isoformat()
        return record


def _dt(value: str | None) -> datetime | None:
    return None if value is None else datetime.fromisoformat(value)


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


@dataclass(slots=True)
class Watch:
    """What one style observed in one session (journaled via ``as_dict``)."""

    date: str
    open: datetime
    close: datetime
    first_run_at: datetime
    watch_since: datetime
    last_run_at: datetime
    #: Last pass of the previous watch after a restart: bars that pass could not
    #: yet see, up to ``watch_since``, completed unwatched (``None``: first watch).
    unseen_after: datetime | None = None
    in_window_runs: int = 0
    fresh_quotes: int = 0
    stale_quotes: int = 0
    bar_reads: int = 0
    bar_errors: int = 0
    #: A's baseline: the newest fresh ask of this watch.
    last_ask: Decimal | None = None
    last_ask_at: datetime | None = None
    #: B: ends of bars that closed above the line while being watched.
    closes_above: list[datetime] = field(default_factory=list)
    retest_fresh: int = 0
    retest_stale: int = 0
    #: Signals older than the watch: evidence only, never sent.
    replay_only: list[dict[str, str]] = field(default_factory=list)
    #: Live signals, with ``refused`` when nothing was sent for one.
    signals: list[dict[str, str]] = field(default_factory=list)
    not_fired: str | None = None

    def as_dict(self) -> dict:
        return {
            "date": self.date,
            "open": self.open.isoformat(),
            "close": self.close.isoformat(),
            "first_run_at": self.first_run_at.isoformat(),
            "watch_since": self.watch_since.isoformat(),
            "last_run_at": self.last_run_at.isoformat(),
            "unseen_after": _iso(self.unseen_after),
            "in_window_runs": self.in_window_runs,
            "fresh_quotes": self.fresh_quotes,
            "stale_quotes": self.stale_quotes,
            "bar_reads": self.bar_reads,
            "bar_errors": self.bar_errors,
            "last_ask": None if self.last_ask is None else str(self.last_ask),
            "last_ask_at": _iso(self.last_ask_at),
            "closes_above": [value.isoformat() for value in self.closes_above],
            "retest_fresh": self.retest_fresh,
            "retest_stale": self.retest_stale,
            "replay_only": [dict(item) for item in self.replay_only],
            "signals": [dict(item) for item in self.signals],
            "not_fired": self.not_fired,
        }

    @classmethod
    def from_dict(cls, data: Mapping) -> Watch:
        ask = data.get("last_ask")
        return cls(
            date=data["date"],
            open=datetime.fromisoformat(data["open"]),
            close=datetime.fromisoformat(data["close"]),
            first_run_at=datetime.fromisoformat(data["first_run_at"]),
            watch_since=datetime.fromisoformat(data["watch_since"]),
            last_run_at=datetime.fromisoformat(data["last_run_at"]),
            unseen_after=_dt(data.get("unseen_after")),
            in_window_runs=int(data["in_window_runs"]),
            fresh_quotes=int(data["fresh_quotes"]),
            stale_quotes=int(data["stale_quotes"]),
            bar_reads=int(data["bar_reads"]),
            bar_errors=int(data["bar_errors"]),
            last_ask=None if ask is None else Decimal(ask),
            last_ask_at=_dt(data.get("last_ask_at")),
            closes_above=[datetime.fromisoformat(v) for v in data["closes_above"]],
            retest_fresh=int(data["retest_fresh"]),
            retest_stale=int(data["retest_stale"]),
            replay_only=[dict(item) for item in data["replay_only"]],
            signals=[dict(item) for item in data["signals"]],
            not_fired=data.get("not_fired"),
        )


def open_watch(date: str, open_: datetime, close: datetime, now: datetime) -> Watch:
    """The first pass of a session: nothing before ``now`` was observed."""
    return Watch(date, open_, close, now, now, now)


def resume(watch: Watch, now: datetime) -> None:
    """A later pass; a long silence starts a new watch and drops the baseline."""
    if now - watch.last_run_at > MAX_WATCH_GAP:
        watch.unseen_after = watch.last_run_at
        watch.watch_since = now
        watch.last_ask = None
        watch.last_ask_at = None
    watch.last_run_at = now


class RecoveryLineConflict(ValueError):
    """An explicit line differs from the one this plan version already uses."""


def recovery_line(
    plan: PlanView, stored: tuple[Decimal, str] | None, explicit: Decimal | None
) -> tuple[Decimal, str]:
    """(line, source): the stored one wins; a first record takes the input."""
    if stored is not None:
        if explicit is not None and explicit != stored[0]:
            raise RecoveryLineConflict("recovery_line_conflict")
        return stored
    if explicit is not None:
        return explicit, LINE_EXPLICIT
    assert plan.price_upper is not None
    return plan.price_upper, LINE_DEFAULT


def completed_bars(bars: Iterable[Bar], watch: Watch, now: datetime) -> list[Bar]:
    """Regular-session bars that had closed (and settled) by ``now``."""
    return sorted(
        (
            bar
            for bar in bars
            if bar.start >= watch.open
            and bar.end <= watch.close
            and bar.end + BAR_SETTLE <= now
        ),
        key=lambda bar: bar.start,
    )


def _add_replay(watch: Watch, at: datetime, basis: str) -> None:
    stamp = at.isoformat()
    if all(item["signal_at"] != stamp for item in watch.replay_only):
        watch.replay_only.append({"signal_at": stamp, "basis": basis})


def record_replay(style: str, watch: Watch, line: Decimal, bars: list[Bar]) -> None:
    """Signals that completed unwatched, before the watch began (never sent)."""
    previous: Bar | None = None
    for bar in bars:
        unseen = watch.unseen_after is None or bar.end + BAR_SETTLE > watch.unseen_after
        if bar.end <= watch.watch_since and unseen:
            if style == BAR_RETEST and bar.close > line:
                _add_replay(watch, bar.end, "bar_close_above_before_watch")
            elif (
                style == RECOVERY_CROSS
                and bar.high > line
                and (bar.low <= line or (previous and previous.close <= line))
            ):
                _add_replay(watch, bar.end, "bar_cross_before_watch")
        previous = bar


def note_closes(watch: Watch, line: Decimal, bars: list[Bar]) -> None:
    """Remember the bars that closed above the line while being watched."""
    for bar in bars:
        if (
            bar.end > watch.watch_since
            and bar.close > line
            and bar.end not in watch.closes_above
        ):
            watch.closes_above.append(bar.end)


def observe(
    style: str,
    watch: Watch,
    *,
    plan: PlanView,
    line: Decimal,
    now: datetime,
    quote: trigger_rules.Quote | None,
    bars: list[Bar],
) -> Signal | None:
    """Fold one pass into the watch; ``quote`` is ``None`` unless it is fresh.

    ``bars`` are the completed bars of the session as of this pass.
    """
    if style not in ENTRY_STYLES:
        raise ValueError("unknown entry style")
    watch.in_window_runs += 1
    if quote is None:
        watch.stale_quotes += 1
    else:
        watch.fresh_quotes += 1
    if style == RECOVERY_CROSS:
        return None if quote is None else _observe_cross(watch, plan, line, quote)
    return _observe_retest(watch, plan, line, now, quote, bars)


def _observe_cross(
    watch: Watch, plan: PlanView, line: Decimal, quote: trigger_rules.Quote
) -> Signal | None:
    ask, at = quote.best_ask, quote.observed_at
    if ask is None or ask <= 0 or at is None:
        return None
    prior, prior_at = watch.last_ask, watch.last_ask_at
    if prior_at is not None and at <= prior_at:
        return None  # the same (or an older) quote again
    watch.last_ask, watch.last_ask_at = ask, at
    if prior is None or prior_at is None or at - prior_at > MAX_WATCH_GAP:
        return None
    if not prior <= line < ask:
        return None
    if at < watch.watch_since:
        _add_replay(watch, at, "quote_cross_before_watch")
        return None
    assert plan.price_upper is not None
    return Signal(at, min(ask, plan.price_upper), "ask_crossed_recovery_line")


def _observe_retest(
    watch: Watch,
    plan: PlanView,
    line: Decimal,
    now: datetime,
    quote: trigger_rules.Quote | None,
    bars: list[Bar],
) -> Signal | None:
    note_closes(watch, line, bars)
    used = {item.get("bar_end") for item in watch.signals}

    def window(at: datetime) -> datetime | None:
        """The unused watched close whose next bar contains ``at``."""
        for end in watch.closes_above:
            if (
                end > watch.watch_since
                and end <= at < end + BAR_LENGTH
                and end.isoformat() not in used
            ):
                return end
        return None

    if quote is None or quote.observed_at is None:
        if window(now) is not None:
            watch.retest_stale += 1
        return None
    close_end = window(quote.observed_at)
    if close_end is None:
        return None
    watch.retest_fresh += 1
    if quote.best_bid is None or quote.best_bid < line:
        return None
    assert plan.price_lower is not None
    return Signal(
        quote.observed_at, plan.price_lower, "retest_bid_held_line", close_end
    )


def not_fired_reason(style: str, watch: Watch) -> str:
    """Why a session with no live signal did not fire (``NOT_FIRED_REASONS``)."""
    if watch.in_window_runs == 0:
        return "outside_window"
    if style == RECOVERY_CROSS:
        return "no_cross" if watch.fresh_quotes else "quote_stale"
    if not watch.closes_above:
        # no bar data at all proves nothing about closes
        return "no_close_above" if watch.bar_reads else "quote_stale"
    if watch.retest_stale and not watch.retest_fresh:
        return "quote_stale"
    return "no_retest"


def close_watch(style: str, watch: Watch, now: datetime) -> bool:
    """Record the closed not-fired reason once the session is over.

    Not before the last bar has settled: B's reason depends on its close.
    """
    if watch.not_fired is not None or watch.signals or now < watch.close + BAR_SETTLE:
        return False
    watch.not_fired = not_fired_reason(style, watch)
    return True
