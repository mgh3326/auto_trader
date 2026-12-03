"""Which symbols the TREND lane owns on the shared demo account (hk 7643). No I/O.

TREND-TSMOM-v1 trades the same USD-M demo account the pair mirrors onto. The
pair never orders on a symbol the TREND lane holds, so it can never close,
reduce or net a TREND position, and the comparison never mixes the two.

The pair package does not import the TREND package (its static boundary keeps
app modules out). The operator CLI reads the TREND state with SELECT only and
hands this module a ``TrendLane`` snapshot through a ``TrendLaneReader``.

A P4 action is skipped when either holds:

* its symbol has an active TREND signal or a non-terminal TREND intent now, or
* a proven TREND holding window ``[entered_at, exit_at)`` on that symbol covers
  the action's live claim time. This makes a skip stable across runs: an entry
  claimed while TREND held the symbol is not mirrored late once TREND exits.

A P4 exit whose entry was skipped is skipped too, so it never refuses as an
exit without a demo parent.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass

from app.services.brokers.binance.usdm_demo_live_pair.p4_journal import P4Action

# Closed reasons. A skip is not a failure; an unreadable lane blocks every pair.
SKIP_TREND_SYMBOL = "trend_lane_symbol"
SKIP_TREND_ENTRY = "trend_lane_entry_skipped"
SKIP_REASONS = frozenset({SKIP_TREND_SYMBOL, SKIP_TREND_ENTRY})
BLOCK_TREND_UNREADABLE = "trend_lane_unreadable"


class TrendLaneUnreadable(RuntimeError):
    """The TREND state cannot be read completely; every pair is blocked."""


@dataclass(frozen=True)
class HeldWindow:
    """A proven TREND holding window; ``end`` is ``None`` while still open."""

    symbol: str
    start: dt.datetime
    end: dt.datetime | None


@dataclass(frozen=True)
class TrendLane:
    active_symbols: frozenset[str]
    held_windows: tuple[HeldWindow, ...] = ()

    def __post_init__(self) -> None:
        for window in self.held_windows:
            if window.start.tzinfo is None or (
                window.end is not None and window.end.tzinfo is None
            ):
                raise TrendLaneUnreadable("naive TREND window time")


TrendLaneReader = Callable[[], Awaitable[TrendLane]]


def _claim_instant(action: P4Action) -> dt.datetime | None:
    try:
        parsed = dt.datetime.fromisoformat(action.claim_time)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _symbol_covered(action: P4Action, lane: TrendLane) -> bool:
    if action.symbol in lane.active_symbols:
        return True
    windows = [w for w in lane.held_windows if w.symbol == action.symbol]
    if not windows:
        return False
    at = _claim_instant(action)
    if at is None:
        # TREND held this symbol at some point and the claim time is unknown:
        # skipping never orders, so it is the safe side.
        return True
    return any(w.start <= at and (w.end is None or at < w.end) for w in windows)


def trend_skip_reason(
    action: P4Action, lane: TrendLane, actions: Sequence[P4Action]
) -> str | None:
    """The closed skip reason for one P4 action, or ``None`` to mirror it."""
    if _symbol_covered(action, lane):
        return SKIP_TREND_SYMBOL
    if action.is_exit and action.entry_key is not None:
        entry = next(
            (a for a in actions if a.claim_key == action.entry_key and not a.is_exit),
            None,
        )
        if entry is not None and _symbol_covered(entry, lane):
            return SKIP_TREND_ENTRY
    return None
