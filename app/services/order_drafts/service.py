"""hk 8543 — the single writer of the order draft box.

``save_draft`` validates a command, serializes one ``draft_key`` with an
advisory lock, writes the next version and (when one exists) the ``superseded``
event for the previous version in the same transaction. ``withdraw_draft``
writes a ``withdrawn`` event and ``skip_draft`` (hk 8577) a ``skipped`` event.
MCP callers may still withdraw or skip operator drafts. The board has no
route for either action. Both only close a draft and record the actor.
``list_drafts``/``get_draft`` read.

Saving has no side effect: no order, order proposal, send intent, reservation,
E1 intent or ledger row. Nothing here commits; the caller owns the transaction.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.order_drafts import store
from app.services.order_drafts.store import DraftGroup, StoredVersion
from app.services.order_drafts.vocabulary import (
    ACCOUNT_MODES,
    DRAFT_KEY_PATTERN,
    GROUP_KEY_PATTERN,
    MARKETS,
    MAX_NOTE_LENGTH,
    DraftCommand,
    NormalizedDraft,
    OrderDraftRefused,
    normalize,
)


def _key(value: object, *, code: str, field: str) -> str:
    if not isinstance(value, str):
        raise OrderDraftRefused(code, field=field)
    cleaned = value.strip()
    if not cleaned:
        raise OrderDraftRefused(code, field=field)
    return cleaned


def _check_draft_key(draft_key: object) -> str:
    key = _key(draft_key, code="invalid_draft_key", field="draft_key")
    if not DRAFT_KEY_PATTERN.fullmatch(key):
        raise OrderDraftRefused("invalid_draft_key", field="draft_key")
    return key


async def lock_draft_key(db: AsyncSession, draft_key: str) -> None:
    """Hold one ``draft_key`` until the transaction ends (hk 8546).

    ``save_draft`` and ``withdraw_draft`` take the same lock; a caller that reads
    a draft and then writes it holds it across the two.
    """
    await store.lock_key(db, _check_draft_key(draft_key))


async def save_draft(
    db: AsyncSession,
    command: DraftCommand,
    *,
    now: datetime | None = None,
) -> StoredVersion:
    """Store one version; return it. The caller commits."""
    now = now or datetime.now(UTC)
    draft = normalize(command, now=now)
    await store.lock_key(db, draft.draft_key)
    latest = await store.read_latest(db, draft.draft_key, now=now)
    if draft.source != "operator" and (
        draft.draft_key.startswith("op:") or (latest and latest.source == "operator")
    ):
        raise OrderDraftRefused("operator_owned", field="draft_key")
    previous = latest.version if latest else None
    version = (previous or 0) + 1
    await store.insert_draft(db, draft, version=version)
    if previous is not None:
        await store.insert_event(
            db,
            draft_key=draft.draft_key,
            version=previous,
            kind="superseded",
            actor=draft.created_by,
            reason=f"superseded_by_version_{version}",
        )
    stored = await store.read_version(db, draft.draft_key, version, now=now)
    if stored is None:
        raise RuntimeError("the stored draft version is not readable")
    return stored


async def withdraw_draft(
    db: AsyncSession,
    draft_key: str,
    *,
    actor: str,
    reason: str | None = None,
    now: datetime | None = None,
) -> StoredVersion:
    """Withdraw the latest version; return it with the new event."""
    now = now or datetime.now(UTC)
    key = _check_draft_key(draft_key)
    who = _key(actor, code="invalid_actor", field="actor")
    if len(who) > 128:
        raise OrderDraftRefused("invalid_actor", field="actor")
    if reason is not None and not isinstance(reason, str):
        raise OrderDraftRefused("invalid_note", field="reason")
    await store.lock_key(db, key)
    latest = await store.read_latest(db, key, now=now)
    if latest is None:
        raise OrderDraftRefused("draft_not_found", field="draft_key")
    if not latest.open:
        raise OrderDraftRefused("draft_not_open", field="draft_key")
    await store.insert_event(
        db,
        draft_key=key,
        version=latest.version,
        kind="withdrawn",
        actor=who,
        reason=reason,
    )
    stored = await store.read_version(db, key, latest.version, now=now)
    if stored is None:
        raise RuntimeError("the withdrawn draft version is not readable")
    return stored


async def skip_draft(
    db: AsyncSession,
    draft_key: str,
    *,
    version: int,
    actor: str,
    reason: str,
    now: datetime | None = None,
) -> StoredVersion:
    """Record that the operator passed over one version; the caller commits.

    ``version`` is the one the operator saw: if a newer version exists by now,
    that one was not skipped and the request is refused as ``draft_not_open``.
    """
    now = now or datetime.now(UTC)
    key = _check_draft_key(draft_key)
    who = _key(actor, code="invalid_actor", field="actor")
    if len(who) > 128:
        raise OrderDraftRefused("invalid_actor", field="actor")
    why = _key(reason, code="invalid_note", field="reason")
    if len(why) > MAX_NOTE_LENGTH:
        raise OrderDraftRefused("invalid_note", field="reason")
    if type(version) is not int or version < 1:
        raise OrderDraftRefused("draft_not_found", field="version")
    await store.lock_key(db, key)
    latest = await store.read_latest(db, key, now=now)
    if latest is None:
        raise OrderDraftRefused("draft_not_found", field="draft_key")
    if version > latest.version:
        raise OrderDraftRefused("draft_not_found", field="version")
    if version != latest.version or not latest.open:
        raise OrderDraftRefused("draft_not_open", field="version")
    await store.insert_event(
        db,
        draft_key=key,
        version=version,
        kind="skipped",
        actor=who,
        reason=why,
    )
    stored = await store.read_version(db, key, version, now=now)
    if stored is None:
        raise RuntimeError("the skipped draft version is not readable")
    return stored


async def list_drafts(
    db: AsyncSession,
    *,
    open_only: bool = False,
    market: str | None = None,
    account_mode: str | None = None,
    group_key: str | None = None,
    now: datetime | None = None,
) -> list[DraftGroup]:
    """Latest version of every draft, grouped by ``group_key``."""
    now = now or datetime.now(UTC)
    if market is not None and market not in MARKETS:
        raise OrderDraftRefused("invalid_market", field="market")
    if account_mode is not None and account_mode not in ACCOUNT_MODES:
        raise OrderDraftRefused("invalid_account_mode", field="account_mode")
    if group_key is not None:
        group_key = _key(group_key, code="invalid_group_key", field="group_key")
        if not GROUP_KEY_PATTERN.fullmatch(group_key):
            raise OrderDraftRefused("invalid_group_key", field="group_key")
    groups = await store.list_latest(
        db,
        market=market,
        account_mode=account_mode,
        group_key=group_key,
        now=now,
    )
    if not open_only:
        return groups
    filtered = [
        DraftGroup(
            group_key=group.group_key,
            drafts=tuple(draft for draft in group.drafts if draft.open),
        )
        for group in groups
    ]
    return [group for group in filtered if group.drafts]


async def get_draft(
    db: AsyncSession, draft_key: str, *, now: datetime | None = None
) -> list[StoredVersion] | None:
    """Every version of one draft, oldest first, with each version's events."""
    now = now or datetime.now(UTC)
    return await store.read_all(db, _check_draft_key(draft_key), now=now)


__all__ = [
    "DraftGroup",
    "NormalizedDraft",
    "OrderDraftRefused",
    "StoredVersion",
    "get_draft",
    "list_drafts",
    "lock_draft_key",
    "save_draft",
    "skip_draft",
    "withdraw_draft",
]
