"""hk 8577 — the board list: status, touch and cash derived on read.

Reads stored data only and writes nothing. The caller owns the (READ ONLY)
transaction and passes one clock for the whole response.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.order_drafts import reader
from app.services.order_drafts.cash import build_cash_view
from app.services.order_drafts.status import (
    ONE_MINUTE,
    SUBMISSION_EVENT_KINDS,
    PriceEvidence,
    SessionState,
    decimal_text,
    derive_status,
    first_touch,
    lifetime,
    session_state,
)
from app.services.order_drafts.store import DraftGroup, StoredVersion
from app.services.order_drafts.vocabulary import CLOSING_EVENT_KINDS

_NO_STATUS: dict[str, Any] = {
    "status": None,
    "status_reason": None,
    "price": None,
    "price_observed_at": None,
    "price_source": None,
    "distance_bp": None,
}

_Prices = dict[tuple[str, str], tuple[PriceEvidence | None, PriceEvidence | None]]


def _number(value: str | None) -> Decimal | None:
    return None if value is None else Decimal(value)


async def _status(
    db: AsyncSession,
    draft: StoredVersion,
    *,
    now: datetime,
    prices: _Prices,
) -> dict[str, Any]:
    state: SessionState = session_state(draft.session, now)
    key = (draft.session, draft.symbol)
    if key not in prices:
        intraday = daily = None
        if state.phase in ("open", "hours_unknown"):
            intraday = await reader.read_intraday(
                db, session=draft.session, symbol=draft.symbol, now=now
            )
        elif state.phase != "unknown":
            daily = await reader.read_daily(
                db, session=draft.session, symbol=draft.symbol, now=now
            )
        prices[key] = (intraday, daily)
    intraday, daily = prices[key]
    result = derive_status(
        side=draft.side,
        limit_price=_number(draft.limit_price),
        stop_price=_number(draft.stop_price),
        valid_until=datetime.fromisoformat(draft.valid_until),
        state=state,
        intraday=intraday,
        daily=daily,
        now=now,
    )
    evidence = result.evidence
    return {
        "status": result.status,
        "status_reason": result.reason,
        "price": None if evidence is None else decimal_text(evidence.price),
        "price_observed_at": None
        if evidence is None
        else evidence.observed_at.isoformat(),
        "price_source": None if evidence is None else evidence.source,
        "distance_bp": result.distance_bp,
    }


async def _touch(
    db: AsyncSession, draft: StoredVersion, *, now: datetime
) -> dict[str, Any]:
    """``touched_not_bought`` is ``None`` only when the bars could not be read."""
    untouched = {"touched_not_bought": False, "touched_at": None}
    limit_price = _number(draft.limit_price)
    if limit_price is None or any(
        event.kind in SUBMISSION_EVENT_KINDS for event in draft.events
    ):
        return untouched
    start, end = lifetime(
        created_at=datetime.fromisoformat(draft.created_at),
        valid_until=datetime.fromisoformat(draft.valid_until),
        closed_at=[
            datetime.fromisoformat(event.created_at)
            for event in draft.events
            if event.kind in CLOSING_EVENT_KINDS
        ],
        now=now,
    )
    if end - start < ONE_MINUTE:
        return untouched
    bars = await reader.read_touch_bars(
        db,
        session=draft.session,
        symbol=draft.symbol,
        side=draft.side,
        limit_price=limit_price,
        start=start,
        end=end,
    )
    if bars is None:
        return {"touched_not_bought": None, "touched_at": None}
    touched = first_touch(
        bars, side=draft.side, limit_price=limit_price, start=start, end=end
    )
    if touched is None:
        return untouched
    return {"touched_not_bought": True, "touched_at": touched.isoformat()}


async def board_view(
    db: AsyncSession,
    groups: Sequence[DraftGroup],
    open_groups: Sequence[DraftGroup],
    *,
    now: datetime,
) -> dict[str, Any]:
    """Annotate ``groups`` and add the cash view of every open draft.

    ``open_groups`` is unfiltered: narrowing the list by market or group must
    not make an account look richer than its open drafts leave it.
    """
    prices: _Prices = {}
    annotated: list[dict[str, Any]] = []
    for group in groups:
        drafts = []
        for draft in group.drafts:
            status = (
                await _status(db, draft, now=now, prices=prices)
                if draft.open
                else _NO_STATUS
            )
            drafts.append(
                {**draft.as_dict(), **status, **await _touch(db, draft, now=now)}
            )
        annotated.append({"group_key": group.group_key, "drafts": drafts})

    open_drafts = [draft for group in open_groups for draft in group.drafts]
    snapshots = {
        account_mode: await reader.read_cash_snapshot(db, account_mode)
        for account_mode in sorted({draft.account_mode for draft in open_drafts})
    }
    return {
        "groups": annotated,
        "cash": build_cash_view(open_drafts, snapshots, now=now),
    }
