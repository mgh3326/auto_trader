"""Pure event state per market: market_event (hk 6026) and Upbit notices (hk 6787).

A deposit/withdrawal suspension is its own flag. It is never read as a trading
halt: a market whose deposits are suspended can still have a live book.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime

from app.services.upbit_exec_candidates import contracts as c
from app.services.upbit_market_event import (
    STATE_STALE,
    STATE_UNKNOWN,
    STATE_WARNING,
    MarketEventState,
)

NOTICE_FEED_OK = "ok"
NOTICE_FEED_STALE = "stale"
NOTICE_FEED_EMPTY = "empty"
NOTICE_FEED_UNREADABLE = "unreadable"

DEPOSIT_SUSPENDED = "suspended"
DEPOSIT_RESUMED = "resumed"
DEPOSIT_NONE_NOTICED = "none_noticed"
DEPOSIT_UNKNOWN = "unknown"

_EVENT_KINDS = frozenset(
    {
        "warning_designation",
        "warning_release",
        "delisting",
        "deposit_withdrawal_suspend",
        "deposit_withdrawal_resume",
    }
)


@dataclass(frozen=True, slots=True)
class Notice:
    """One stored Upbit notice attributed to a single base ticker."""

    base: str
    kind: str
    released_at: datetime
    source_event_id: str
    first_received_at: datetime | None


@dataclass(frozen=True, slots=True)
class NoticeFeed:
    state: str
    newest_received_at: datetime | None

    def as_dict(self) -> dict[str, object]:
        return {
            "state": self.state,
            "newest_received_at": (
                None
                if self.newest_received_at is None
                else self.newest_received_at.isoformat()
            ),
        }


def notice_feed_state(newest_received_at: datetime | None, now: datetime) -> str:
    if newest_received_at is None:
        return NOTICE_FEED_EMPTY
    if now - newest_received_at > c.NOTICE_FEED_STALE_AFTER:
        return NOTICE_FEED_STALE
    return NOTICE_FEED_OK


@dataclass(frozen=True, slots=True)
class EventView:
    market_event_state: str
    market_event_observed_at: datetime | None
    caution_types: tuple[str, ...]
    deposit_withdrawal: str
    delisting_notice: bool | None
    warning_notice: str | None
    notices: tuple[Notice, ...]
    reasons: tuple[str, ...]
    token_unlock: dict[str, str] = field(
        default_factory=lambda: {
            "state": c.TOKEN_UNLOCK_STATE,
            "reason": c.TOKEN_UNLOCK_REASON,
        }
    )

    def as_dict(self) -> dict[str, object]:
        return {
            "market_event_state": self.market_event_state,
            "market_event_observed_at": (
                None
                if self.market_event_observed_at is None
                else self.market_event_observed_at.isoformat()
            ),
            "caution_types": list(self.caution_types),
            "deposit_withdrawal": self.deposit_withdrawal,
            "trading_halt_inferred_from_deposit_withdrawal": False,
            "delisting_notice": self.delisting_notice,
            "warning_notice": self.warning_notice,
            "notices": [
                {
                    "kind": n.kind,
                    "released_at": n.released_at.isoformat(),
                    "source_event_id": n.source_event_id,
                }
                for n in self.notices
            ],
            "token_unlock": dict(self.token_unlock),
            "reasons": list(self.reasons),
        }


def group_notices(notices: Iterable[Notice]) -> dict[str, list[Notice]]:
    grouped: dict[str, list[Notice]] = {}
    for notice in notices:
        if notice.kind in _EVENT_KINDS:
            grouped.setdefault(notice.base, []).append(notice)
    for rows in grouped.values():
        rows.sort(key=lambda n: (n.released_at, n.source_event_id))
    return grouped


def judge(
    *,
    market: str,
    market_event: MarketEventState | None,
    notices: Iterable[Notice],
    feed: NoticeFeed,
) -> EventView:
    """Fold one market's event inputs into closed reasons.

    ``notices`` are this market's base-ticker notices inside the window, any order.
    """
    rows = sorted(notices, key=lambda n: (n.released_at, n.source_event_id))
    reasons: list[str] = []

    if market_event is None:
        state, observed_at, caution_types = STATE_UNKNOWN, None, ()
    else:
        state = market_event.state
        observed_at = market_event.observed_at
        caution_types = market_event.caution_types
    if state in (STATE_UNKNOWN, STATE_STALE):
        reasons.append(c.REASON_UNKNOWN_EVENT_STATE)

    feed_known = feed.state == NOTICE_FEED_OK
    if not feed_known and c.REASON_UNKNOWN_EVENT_STATE not in reasons:
        reasons.append(c.REASON_UNKNOWN_EVENT_STATE)

    warning_rows = [
        n for n in rows if n.kind in ("warning_designation", "warning_release")
    ]
    warning_notice = warning_rows[-1].kind if warning_rows else None
    # A designation notice newer than the stored market_event observation is an
    # event the stored state has not seen yet.
    notice_warning = warning_notice == "warning_designation" and (
        observed_at is None or warning_rows[-1].released_at > observed_at
    )
    if state == STATE_WARNING or notice_warning:
        reasons.append(c.REASON_WARNING)
    if caution_types and state not in (STATE_UNKNOWN, STATE_STALE):
        reasons.append(c.REASON_CAUTION)

    deposit_rows = [
        n
        for n in rows
        if n.kind in ("deposit_withdrawal_suspend", "deposit_withdrawal_resume")
    ]
    if not feed_known:
        deposit = DEPOSIT_UNKNOWN
    elif not deposit_rows:
        deposit = DEPOSIT_NONE_NOTICED
    elif deposit_rows[-1].kind == "deposit_withdrawal_suspend":
        deposit = DEPOSIT_SUSPENDED
    else:
        deposit = DEPOSIT_RESUMED
    if deposit == DEPOSIT_SUSPENDED:
        reasons.append(c.REASON_DEPOSIT_WITHDRAWAL_SUSPENDED)

    delisting: bool | None = any(n.kind == "delisting" for n in rows)
    if delisting:
        reasons.append(c.REASON_DELISTING_NOTICE)
    elif not feed_known:
        delisting = None

    return EventView(
        market_event_state=state,
        market_event_observed_at=observed_at,
        caution_types=tuple(caution_types),
        deposit_withdrawal=deposit,
        delisting_notice=delisting,
        warning_notice=warning_notice,
        notices=tuple(rows),
        reasons=tuple(r for r in c.EVENT_REASONS if r in reasons),
    )


def event_change(
    current: tuple[str, ...], previous: Mapping[str, list[str]] | None, market: str
) -> dict[str, object]:
    """Event reasons added or removed since the previous stored snapshot."""
    if previous is None:
        return {"previous": None}
    if market not in previous:
        # Not a candidate last time: its event reasons were not read then, so
        # nothing can be called added or removed.
        return {"previous": "not_a_candidate", "added": None, "removed": None}
    before = set(previous[market])
    after = set(current)
    return {
        "previous": "present",
        "added": [r for r in c.EVENT_REASONS if r in after - before],
        "removed": [r for r in c.EVENT_REASONS if r in before - after],
    }
