"""Closed vocabulary of the KR symbol funnel (hk 8013)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import time
from typing import Final

#: Why a symbol did not move on from a stage. ``unknown`` always names the
#: missing source in ``missing_source``; the other five are positive findings.
REASONS: Final[tuple[str, ...]] = (
    "not_targeted",
    "delayed",
    "condition_not_met",
    "policy_hold",
    "order_unfilled",
    "unknown",
)

#: ``passed`` — the stage let the symbol through; ``blocked`` — it stopped here
#: for one closed reason; ``unknown`` — stored data cannot say (reason
#: ``unknown`` and a ``missing_source``); ``not_reached`` — an earlier stage
#: already explains the outcome, so this one is not judged.
STATES: Final[tuple[str, ...]] = ("passed", "blocked", "unknown", "not_reached")

STAGES: Final[tuple[str, ...]] = (
    "nxt_eligibility",
    "collection_target",
    "first_minute",
    "candidate_scoring",
    "level_plan",
    "trigger_order",
)
VERDICT: Final[str] = "verdict"


@dataclass(frozen=True, slots=True)
class SessionSpec:
    """One KR trading session as the stored minute rows label it (KST window)."""

    name: str
    venue: str
    segment: str
    start: time
    end: time
    plan_market: str
    expected_minutes: int

    @property
    def is_nxt(self) -> bool:
        return self.venue == "NTX"


SESSIONS: Final[tuple[SessionSpec, ...]] = (
    SessionSpec("nxt_pre", "NTX", "NXT_PRE", time(8, 0), time(8, 50), "kr_nxt", 50),
    SessionSpec("regular", "KRX", "KRX_REGULAR", time(9, 0), time(15, 30), "kr", 390),
    SessionSpec(
        "nxt_after", "NTX", "NXT_POST", time(15, 40), time(20, 0), "kr_nxt", 260
    ),
)
SESSION_BY_NAME: Final[dict[str, SessionSpec]] = {s.name: s for s in SESSIONS}

#: A first closed minute that became knowable later than this after the bar
#: closed is ``delayed`` (same default as hk 6421 ``max_lag_seconds``).
FIRST_MINUTE_MAX_LAG_SECONDS: Final[int] = 600

#: Level-plan watch reasons -> funnel reason. Plan geometry and operator bounds
#: are policy; missing or late inputs are data, never a decision.
PLAN_WATCH_REASON: Final[dict[str, str]] = {
    "watchlist_side_sell_only": "policy_hold",
    "watchlist_max_buy_below_zone": "policy_hold",
    "daily_plan_row_not_actionable": "policy_hold",
    "scoring_run_excluded": "policy_hold",
    "halted_suspect": "policy_hold",
    "symbol_not_nxt_eligible": "policy_hold",
    "zone_empty": "policy_hold",
    "risk_too_wide": "policy_hold",
    "target_too_close": "policy_hold",
    "budget_below_one_share": "policy_hold",
    "budget_below_min_notional": "policy_hold",
    "stale_bars": "delayed",
    "expiry_passed": "delayed",
    "insufficient_history": "unknown",
    "bars_unavailable": "unknown",
    "price_missing": "unknown",
    "calendar_unknown": "unknown",
    "fx_unavailable": "unknown",
}

#: Plan watch reasons that are missing data: the source named for ``unknown``.
PLAN_WATCH_MISSING_SOURCE: Final[dict[str, str]] = {
    "insufficient_history": "public.kr_candles_1d (history shorter than the rule needs)",
    "bars_unavailable": "public.kr_candles_1d (no bars)",
    "price_missing": "public.kr_candles_1d (no last close)",
    "calendar_unknown": "market_events.session_calendar (date not classified)",
    "fx_unavailable": "USD/KRW rate (not a KR input; unexpected)",
}
