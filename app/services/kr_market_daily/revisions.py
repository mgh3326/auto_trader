"""Pure rules for confirmed investor-flow revisions (hk 8034).

Naver's daily investor row for a session T is first published as a tentative value
(equal to the 18:30 intraday cumulative) and keeps being revised until about 09:42 KST
of the next session (observed 2026-12-02: 5-6 group codes changed for 2026-12-01).
The value is treated as confirmed only when it was received at or after
``CONFIRMED_AFTER`` KST of the next XKRX session. A calendar that cannot name that
session keeps the value tentative.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
CONFIRMED_AFTER = time(10, 0)
TENTATIVE = "tentative"
CONFIRMED = "confirmed"
VALUE_FIELDS = (
    "net_amount",
    "buy_amount",
    "sell_amount",
    "buy_quantity",
    "sell_quantity",
)


def confirmation_boundary(trade_date: date) -> datetime | None:
    """First instant a daily value for ``trade_date`` may count as confirmed."""
    from app.services.market_events.session_calendar import next_trading_session

    following = next_trading_session("kr", trade_date)
    if following is None:
        return None
    return datetime.combine(following, CONFIRMED_AFTER, tzinfo=KST)


def basis_for(trade_date: date, received_at: datetime) -> str:
    """``confirmed`` only when the receipt time is provably past the boundary."""
    if received_at.tzinfo is None:
        raise ValueError("received_at must be timezone-aware")
    boundary = confirmation_boundary(trade_date)
    if boundary is not None and received_at.astimezone(UTC) >= boundary.astimezone(UTC):
        return CONFIRMED
    return TENTATIVE


@dataclass(frozen=True)
class KnownValue:
    """The latest stored value of one investor group and whether it was confirmed."""

    values: Mapping[str, Decimal | None]
    last_seq: int
    confirmed: bool


def _same(known: Mapping[str, Decimal | None], row: Mapping[str, Any]) -> bool:
    return all(known.get(field) == row.get(field) for field in VALUE_FIELDS)


def plan_revisions(
    known: Mapping[str, KnownValue],
    observed: Iterable[Mapping[str, Any]],
    *,
    basis: str,
) -> list[dict[str, Any]]:
    """Rows to append for one (market, trade_date); nothing when nothing changed.

    A revision is due when the group has no stored value, when any value differs from
    the latest stored one, or when ``basis`` is confirmed and no confirmed value exists
    yet (the confirmation itself is a fact even if the numbers did not move).
    """
    if basis not in {TENTATIVE, CONFIRMED}:
        raise ValueError("basis must be tentative or confirmed")
    planned: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in observed:
        code = row["investor_code"]
        if code in seen:
            raise ValueError("observation repeats an investor group")
        seen.add(code)
        latest = known.get(code)
        if latest is not None:
            if latest.confirmed and basis == TENTATIVE:
                continue  # a confirmed value is never superseded by a tentative one
            changed = not _same(latest.values, row)
            first_confirmation = basis == CONFIRMED and not latest.confirmed
            if not changed and not first_confirmation:
                continue
        planned.append(
            {
                **row,
                "basis": basis,
                "revision_seq": (latest.last_seq if latest else 0) + 1,
            }
        )
    return planned
