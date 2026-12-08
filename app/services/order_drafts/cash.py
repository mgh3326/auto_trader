"""hk 8577 — per-account cash against the open buy drafts (pure).

One entry per (account mode, currency) that has an open draft. ``cash`` is the
stored account value snapshot, not a broker's orderable amount. Unknown is
``None`` with a closed reason, never 0.

``open_buy_notional`` sums the open ``buy``/``add_on`` drafts. Drafts sharing a
``group_key`` are alternatives, so each group counts once per account at its
largest member. A member that cannot be sized (no ``quantity``×``limit_price``
and no ``max_notional``) makes the total unknown.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Context, Decimal, InvalidOperation
from typing import Any, Final

from app.services.market_events.session_calendar import Market, trading_session_status
from app.services.order_drafts.status import ET, KST, decimal_text
from app.services.order_drafts.store import StoredVersion

#: Account mode -> its snapshot series prefix. A mode without one (every mock
#: account) has no stored cash.
SERIES_PREFIX: Final[dict[str, str]] = {
    "kis_live": "kis:kis_live:",
    "toss_live": "toss:toss_live:",
    "upbit_live": "upbit:upbit:",
}
#: Snapshot reasons under which the stored amount cannot be trusted.
_UNTRUSTED: Final[frozenset[str]] = frozenset(
    {
        "account_identity_unknown",
        "duplicate_cash",
        "cash_duplicate_currency",
        "invalid_broker_balance",
    }
)
_MAX_GAP_DAYS: Final = 31
_EXACT: Final = Context(prec=100)


@dataclass(frozen=True, slots=True)
class CashSnapshot:
    account: str
    observed_at: datetime
    cash: Mapping[str, Any]
    reasons: Sequence[str]


def _calendar(account_mode: str, currency: str) -> Market | None:
    """``None`` means every calendar day trades (crypto)."""
    if account_mode == "upbit_live":
        return None
    return "us" if currency == "USD" else "kr"


def is_stale(observed_at: datetime, *, calendar: Market | None, now: datetime) -> bool:
    """More than one trading day has begun since the snapshot's local date."""
    zone = ET if calendar == "us" else KST
    then = observed_at.astimezone(zone).date()
    today = now.astimezone(zone).date()
    gap = (today - then).days
    if calendar is None or gap > _MAX_GAP_DAYS:
        return gap > 1
    sessions = 0
    for offset in range(1, gap + 1):
        status = trading_session_status(calendar, then + timedelta(days=offset))
        if status == "unknown":
            return True
        sessions += status == "open"
    return sessions > 1


def _amount(
    snapshot: CashSnapshot | None,
    *,
    account_mode: str,
    currency: str,
    now: datetime,
) -> Decimal | None:
    if snapshot is None or _UNTRUSTED.intersection(snapshot.reasons):
        return None
    if snapshot.account.endswith(":identity_unknown"):
        return None
    raw = snapshot.cash.get(currency)
    if raw is None or isinstance(raw, bool):
        return None
    try:
        amount = Decimal(str(raw))
    except InvalidOperation:
        return None
    if not amount.is_finite() or amount < 0:
        return None
    if is_stale(
        snapshot.observed_at,
        calendar=_calendar(account_mode, currency),
        now=now,
    ):
        return None
    return amount


def draft_notional(draft: StoredVersion) -> Decimal | None:
    if draft.quantity is not None and draft.limit_price is not None:
        return _EXACT.multiply(Decimal(draft.quantity), Decimal(draft.limit_price))
    return None if draft.max_notional is None else Decimal(draft.max_notional)


def build_cash_view(
    open_drafts: Iterable[StoredVersion],
    snapshots: Mapping[str, CashSnapshot | None],
    *,
    now: datetime,
) -> list[dict[str, Any]]:
    """``snapshots`` maps an account mode to its newest stored account row."""
    groups: dict[tuple[str, str], dict[str, list[Decimal | None]]] = {}
    for draft in open_drafts:
        account = groups.setdefault((draft.account_mode, draft.currency), {})
        if draft.side == "buy":
            account.setdefault(draft.group_key, []).append(draft_notional(draft))

    view: list[dict[str, Any]] = []
    for (account_mode, currency), alternatives in sorted(groups.items()):
        snapshot = snapshots.get(account_mode)
        cash = _amount(snapshot, account_mode=account_mode, currency=currency, now=now)
        total: Decimal | None = Decimal(0)
        for sizes in alternatives.values():
            known = [size for size in sizes if size is not None]
            if len(known) != len(sizes):
                total = None
                break
            total = _EXACT.add(total, max(known))
        after = None if cash is None or total is None else _EXACT.subtract(cash, total)
        view.append(
            {
                "account_mode": account_mode,
                "currency": currency,
                "cash": None if cash is None else decimal_text(cash),
                "cash_reason": "cash_unknown" if cash is None else None,
                "cash_observed_at": None
                if snapshot is None
                else snapshot.observed_at.isoformat(),
                "open_buy_notional": None if total is None else decimal_text(total),
                "open_buy_notional_reason": "notional_unknown"
                if total is None
                else None,
                "cash_after_all": None if after is None else decimal_text(after),
            }
        )
    return view
