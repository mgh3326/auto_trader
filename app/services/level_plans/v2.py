"""Plan v2 fields: the stored shape ``level-plan-v1`` numbers map into (hk 8002).

Plumbing only. :func:`derive` is a pure mapping from what a v1 plan already says
(market, state, buy zone, ``mock_only``, cutoff) to the v2 fields; it decides
nothing about when or at what price to trade. The store writes its result, and
the read API derives the same fields for rows stored before this revision, so
one function defines the mapping for both.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from app.services.level_plans.vocabulary import MARKET_VENUE_SESSIONS

__all__ = ["PlanV2", "derive", "plain"]

_KST = ZoneInfo("Asia/Seoul")
#: NXT pre-market closes at 08:50 KST; a ``kr_nxt`` plan built before then is for
#: the pre-market, any later one is for the after-market (hk 7625 windows).
_NXT_PRE_END_MINUTES = 8 * 60 + 50

_VENUE = {
    "kr": "KRX",
    "kr_nxt": "NXT",
    "us": "US",
    "us_day": "US_DAY",
    "upbit": "UPBIT",
    "binance": "BINANCE",
}
_SESSION = {
    "kr": "krx_regular",
    "us": "us_regular",
    "us_day": "us_day",
    "upbit": "crypto_24h",
    "binance": "crypto_24h",
}


def plain(value: Decimal | None) -> str | None:
    """Exact decimal text without exponent or padding (``118000``, ``0.01``)."""
    if value is None:
        return None
    return format(value.normalize(), "f")


@dataclass(frozen=True, slots=True)
class PlanV2:
    session: str
    venue: str
    account_type: str
    side: str
    rule_version: str
    horizon: str
    trigger_kind: str | None
    trigger_params: dict[str, str] | None
    price_method: str | None
    price_lower: Decimal | None
    price_upper: Decimal | None
    judgement: str | None = None
    thesis_state: str | None = None
    next_review_date: str | None = None


def derive(
    *,
    market: str,
    state: str,
    buy_limit_price: Decimal | None,
    buy_max_price: Decimal | None,
    mock_only: bool,
    cutoff_at: datetime,
    rules_version: str,
) -> PlanV2:
    """Map one ``level-plan-v1`` plan into the v2 fields."""
    session = _session(market, cutoff_at)
    venue = _VENUE[market]
    if (market, venue, session) not in MARKET_VENUE_SESSIONS:  # pragma: no cover
        raise ValueError(f"no v2 mapping for {market}/{venue}/{session}")
    active = state == "active"
    return PlanV2(
        session=session,
        venue=venue,
        account_type=_account_type(market, mock_only),
        side="buy",
        rule_version=rules_version,
        horizon="short",
        trigger_kind="price_at_or_below" if active else None,
        trigger_params=(
            {"price": plain(buy_limit_price)}
            if active and buy_limit_price is not None
            else None
        ),
        price_method="limit_zone" if active else None,
        price_lower=buy_limit_price if active else None,
        price_upper=buy_max_price if active else None,
    )


def _session(market: str, cutoff_at: datetime) -> str:
    if market == "kr_nxt":
        local = cutoff_at.astimezone(_KST)
        pre = local.hour * 60 + local.minute < _NXT_PRE_END_MINUTES
        return "nxt_pre" if pre else "nxt_after"
    return _SESSION[market]


def _account_type(market: str, mock_only: bool) -> str:
    if not mock_only:
        return "live"
    return "demo" if market == "binance" else "mock"
