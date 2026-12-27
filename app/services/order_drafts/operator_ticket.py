"""Validation and replay for the board chart's storage-only ticket."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import asdict
from datetime import datetime
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.mcp_server.tick_size import get_tick_size_kr
from app.services.order_drafts import service, store
from app.services.order_drafts.vocabulary import (
    DraftCommand,
    NormalizedDraft,
    OrderDraftRefused,
    normalize,
)

OPERATOR_KEY = re.compile(r"op:[A-Za-z0-9_.:-]{8,64}")
DECIMAL_TEXT = re.compile(r"[+-]?[0-9]+(?:\.[0-9]+)?")
INVALID_TEXT = re.compile(r"[\x00\ud800-\udfff]")


def _validate_ticket(command: DraftCommand, *, now: datetime) -> NormalizedDraft:
    if not OPERATOR_KEY.fullmatch(command.draft_key):
        raise OrderDraftRefused("invalid_draft_key", field="draft_key")
    if command.market not in ("kr", "kr_nxt"):
        raise OrderDraftRefused("market_not_supported", field="market")
    if command.account_mode not in ("kis_live", "toss_live"):
        raise OrderDraftRefused("account_not_supported", field="account_mode")
    for field in ("limit_price", "target_price", "stop_price"):
        value = getattr(command, field)
        if value is not None and (
            not isinstance(value, str) or not DECIMAL_TEXT.fullmatch(value)
        ):
            raise OrderDraftRefused("invalid_number", field=field)
    for field, code in (
        ("note", "invalid_note"),
        ("reduce_basis", "reduce_basis_required"),
    ):
        value = getattr(command, field)
        if value is not None and INVALID_TEXT.search(value):
            raise OrderDraftRefused(code, field=field)
    if type(command.quantity) is not int:
        raise OrderDraftRefused("invalid_number", field="quantity")
    draft = normalize(command, now=now)
    price = draft.limit_price
    if price is None or price != price.to_integral_value():
        raise OrderDraftRefused("invalid_number", field="limit_price")
    won = int(price)
    if won % get_tick_size_kr(won):
        raise OrderDraftRefused("invalid_number", field="limit_price")
    return draft


def _matches(latest: store.StoredVersion, draft: NormalizedDraft) -> bool:
    for field, value in asdict(draft).items():
        stored = getattr(latest, field)
        if stored is not None and isinstance(value, Decimal):
            stored = Decimal(stored)
        if stored is not None and isinstance(value, datetime):
            stored = datetime.fromisoformat(stored)
        if stored != value:
            return False
    return True


async def save_operator_ticket(
    db: AsyncSession,
    command: DraftCommand,
    *,
    clock: Callable[[], datetime],
    expected_version: int = 0,
) -> tuple[store.StoredVersion, bool]:
    """Check for a replay under the same transaction lock used by save_draft."""
    if type(expected_version) is not int or expected_version < 0:
        raise OrderDraftRefused("invalid_expected_version", field="expected_version")
    draft = _validate_ticket(command, now=clock())
    await service.lock_draft_key(db, draft.draft_key)
    now = clock()
    if draft.valid_until <= now:
        raise OrderDraftRefused("valid_until_past", field="valid_until")
    latest = await store.read_latest(db, draft.draft_key, now=now)
    if latest is not None and latest.open and _matches(latest, draft):
        return latest, True
    if latest is None:
        if expected_version:
            raise OrderDraftRefused("draft_not_found", field="draft_key")
    elif latest.version != expected_version:
        raise OrderDraftRefused("draft_version_changed", field="expected_version")
    elif not latest.open:
        raise OrderDraftRefused("draft_not_open", field="draft_key")
    return await service.save_draft(db, command, now=now), False
