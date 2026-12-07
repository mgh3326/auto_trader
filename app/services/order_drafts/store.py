"""hk 8543 — the only writer of ``review.order_drafts`` and its events.

Both tables are append-only (a database trigger rejects UPDATE, DELETE and
TRUNCATE for every role). This module holds the SQL and the read views; the
service owns the rules. Nothing here commits: the caller owns the transaction.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.order_drafts.vocabulary import NormalizedDraft

_LOCK = text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 8543))")

_INSERT_DRAFT = text(
    """
    INSERT INTO review.order_drafts (
        draft_key, version, kind, account_mode, market, symbol, session, side,
        "trigger", limit_price, quantity, max_notional, currency, target_price,
        stop_price, reduce_basis, quote_price, quote_observed_at, valid_until,
        group_key, source, source_ref, note, created_by
    ) VALUES (
        :draft_key, :version, :kind, :account_mode, :market, :symbol, :session,
        :side, CAST(:trigger AS jsonb), :limit_price, :quantity, :max_notional,
        :currency, :target_price, :stop_price, :reduce_basis, :quote_price,
        :quote_observed_at, :valid_until, :group_key, :source,
        CAST(:source_ref AS jsonb), :note, :created_by
    )
    """
)

_INSERT_EVENT = text(
    """
    INSERT INTO review.order_draft_events (draft_key, version, kind, actor, reason)
    VALUES (:draft_key, :version, :kind, :actor, :reason)
    """
)

_LATEST_VERSION = text(
    "SELECT max(version) AS version FROM review.order_drafts"
    " WHERE draft_key = :draft_key"
)

_READ_VERSION = text(
    """
    SELECT * FROM review.order_drafts
     WHERE draft_key = :draft_key AND version = :version
    """
)

_READ_EVENTS = text(
    """
    SELECT draft_key, version, kind, actor, reason, created_at
      FROM review.order_draft_events
     WHERE draft_key = :draft_key
     ORDER BY version, created_at, id
    """
)

# One row per draft key (its latest version) with that version's events. The
# deterministic tiebreaker keeps a rerun on the same data identical.
_LATEST = text(
    """
    SELECT d.*, e.kind AS event_kind, e.actor AS event_actor,
           e.reason AS event_reason, e.created_at AS event_at
      FROM (
            SELECT DISTINCT ON (draft_key) *
              FROM review.order_drafts
             WHERE (CAST(:market AS text) IS NULL OR market = CAST(:market AS text))
               AND (CAST(:account_mode AS text) IS NULL
                    OR account_mode = CAST(:account_mode AS text))
               AND (CAST(:group_key AS text) IS NULL
                    OR group_key = CAST(:group_key AS text))
             ORDER BY draft_key, version DESC
      ) d
      LEFT JOIN review.order_draft_events e
             ON e.draft_key = d.draft_key AND e.version = d.version
     ORDER BY d.group_key, d.draft_key, e.created_at, e.id
    """
)

_READ_VERSIONS = text(
    """
    SELECT * FROM review.order_drafts
     WHERE draft_key = :draft_key
     ORDER BY version
    """
)

_READ_LATEST_ONE = text(
    """
    SELECT * FROM review.order_drafts
     WHERE draft_key = :draft_key
     ORDER BY version DESC
     LIMIT 1
    """
)


@dataclass(frozen=True, slots=True)
class StoredEvent:
    kind: str
    actor: str
    reason: str | None
    created_at: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "actor": self.actor,
            "reason": self.reason,
            "created_at": self.created_at,
        }


@dataclass(frozen=True, slots=True)
class StoredVersion:
    draft_key: str
    version: int
    kind: str
    account_mode: str
    market: str
    symbol: str
    session: str
    side: str
    trigger: Mapping[str, Any] | None
    limit_price: str | None
    quantity: str | None
    max_notional: str | None
    currency: str
    target_price: str | None
    stop_price: str | None
    reduce_basis: str | None
    quote_price: str | None
    quote_observed_at: str | None
    valid_until: str
    group_key: str
    source: str
    source_ref: Mapping[str, Any] | None
    note: str | None
    created_by: str
    created_at: str
    open: bool
    events: tuple[StoredEvent, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "draft_key": self.draft_key,
            "version": self.version,
            "kind": self.kind,
            "account_mode": self.account_mode,
            "market": self.market,
            "symbol": self.symbol,
            "session": self.session,
            "side": self.side,
            "trigger": self.trigger,
            "limit_price": self.limit_price,
            "quantity": self.quantity,
            "max_notional": self.max_notional,
            "currency": self.currency,
            "target_price": self.target_price,
            "stop_price": self.stop_price,
            "reduce_basis": self.reduce_basis,
            "quote_price": self.quote_price,
            "quote_observed_at": self.quote_observed_at,
            "valid_until": self.valid_until,
            "group_key": self.group_key,
            "source": self.source,
            "source_ref": self.source_ref,
            "note": self.note,
            "created_by": self.created_by,
            "created_at": self.created_at,
            "open": self.open,
            "events": [event.as_dict() for event in self.events],
        }


@dataclass(frozen=True, slots=True)
class DraftGroup:
    group_key: str
    drafts: tuple[StoredVersion, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "group_key": self.group_key,
            "drafts": [draft.as_dict() for draft in self.drafts],
        }


def _row_dict(row: Any) -> dict[str, Any]:
    return dict(row) if isinstance(row, Mapping) else dict(row._mapping)


def _decimal_text(value: Decimal | None) -> str | None:
    return None if value is None else format(value, "f")


def _time_text(value: datetime | None) -> str | None:
    return None if value is None else value.astimezone(UTC).isoformat()


def _event_view(row: Mapping[str, Any]) -> StoredEvent:
    return StoredEvent(
        kind=row["kind"],
        actor=row["actor"],
        reason=row["reason"],
        created_at=_time_text(row["created_at"]) or "",
    )


def is_open(
    valid_until: datetime, events: Sequence[StoredEvent], *, now: datetime
) -> bool:
    """A draft is open while its latest version is live and not withdrawn."""
    return valid_until > now and not any(
        event.kind in ("withdrawn", "superseded") for event in events
    )


def version_view(
    row: Any, *, events: Sequence[StoredEvent], now: datetime
) -> StoredVersion:
    """The API view of one stored version, with exact decimal strings."""
    data = _row_dict(row)
    valid_until = data["valid_until"]
    return StoredVersion(
        draft_key=data["draft_key"],
        version=data["version"],
        kind=data["kind"],
        account_mode=data["account_mode"],
        market=data["market"],
        symbol=data["symbol"],
        session=data["session"],
        side=data["side"],
        trigger=data["trigger"],
        limit_price=_decimal_text(data["limit_price"]),
        quantity=_decimal_text(data["quantity"]),
        max_notional=_decimal_text(data["max_notional"]),
        currency=data["currency"],
        target_price=_decimal_text(data["target_price"]),
        stop_price=_decimal_text(data["stop_price"]),
        reduce_basis=data["reduce_basis"],
        quote_price=_decimal_text(data["quote_price"]),
        quote_observed_at=_time_text(data["quote_observed_at"]),
        valid_until=_time_text(valid_until) or "",
        group_key=data["group_key"],
        source=data["source"],
        source_ref=data["source_ref"],
        note=data["note"],
        created_by=data["created_by"],
        created_at=_time_text(data["created_at"]) or "",
        open=is_open(valid_until, events, now=now),
        events=tuple(events),
    )


async def lock_key(db: AsyncSession, draft_key: str) -> None:
    """Serialize one ``draft_key`` until the transaction ends."""
    await db.execute(_LOCK, {"key": f"review.order_drafts:{draft_key}"})


async def latest_version(db: AsyncSession, draft_key: str) -> int | None:
    value = (
        await db.execute(_LATEST_VERSION, {"draft_key": draft_key})
    ).scalar_one_or_none()
    return None if value is None else int(value)


async def insert_draft(
    db: AsyncSession, draft: NormalizedDraft, *, version: int
) -> None:
    await db.execute(
        _INSERT_DRAFT,
        {
            "draft_key": draft.draft_key,
            "version": version,
            "kind": draft.kind,
            "account_mode": draft.account_mode,
            "market": draft.market,
            "symbol": draft.symbol,
            "session": draft.session,
            "side": draft.side,
            "trigger": None
            if draft.trigger is None
            else json.dumps(dict(draft.trigger)),
            "limit_price": draft.limit_price,
            "quantity": draft.quantity,
            "max_notional": draft.max_notional,
            "currency": draft.currency,
            "target_price": draft.target_price,
            "stop_price": draft.stop_price,
            "reduce_basis": draft.reduce_basis,
            "quote_price": draft.quote_price,
            "quote_observed_at": draft.quote_observed_at,
            "valid_until": draft.valid_until,
            "group_key": draft.group_key,
            "source": draft.source,
            "source_ref": None
            if draft.source_ref is None
            else json.dumps(dict(draft.source_ref)),
            "note": draft.note,
            "created_by": draft.created_by,
        },
    )


async def insert_event(
    db: AsyncSession,
    *,
    draft_key: str,
    version: int,
    kind: str,
    actor: str,
    reason: str | None,
) -> None:
    await db.execute(
        _INSERT_EVENT,
        {
            "draft_key": draft_key,
            "version": version,
            "kind": kind,
            "actor": actor,
            "reason": reason,
        },
    )


async def _events_for(
    db: AsyncSession, draft_key: str, version: int | None = None
) -> list[StoredEvent]:
    rows = (await db.execute(_READ_EVENTS, {"draft_key": draft_key})).all()
    return [
        _event_view(_row_dict(row))
        for row in rows
        if version is None or row.version == version
    ]


async def read_version(
    db: AsyncSession, draft_key: str, version: int, *, now: datetime
) -> StoredVersion | None:
    row = (
        await db.execute(_READ_VERSION, {"draft_key": draft_key, "version": version})
    ).first()
    if row is None:
        return None
    events = await _events_for(db, draft_key, version)
    return version_view(row, events=events, now=now)


async def read_latest(
    db: AsyncSession, draft_key: str, *, now: datetime
) -> StoredVersion | None:
    row = (await db.execute(_READ_LATEST_ONE, {"draft_key": draft_key})).first()
    if row is None:
        return None
    data = _row_dict(row)
    events = await _events_for(db, draft_key, data["version"])
    return version_view(data, events=events, now=now)


async def read_all(
    db: AsyncSession, draft_key: str, *, now: datetime
) -> list[StoredVersion] | None:
    rows = (await db.execute(_READ_VERSIONS, {"draft_key": draft_key})).all()
    if not rows:
        return None
    by_version: dict[int, list[StoredEvent]] = {}
    for row in (await db.execute(_READ_EVENTS, {"draft_key": draft_key})).all():
        event = _row_dict(row)
        by_version.setdefault(event["version"], []).append(_event_view(event))
    return [
        version_view(
            _row_dict(row),
            events=by_version.get(_row_dict(row)["version"], ()),
            now=now,
        )
        for row in rows
    ]


async def list_latest(
    db: AsyncSession,
    *,
    market: str | None,
    account_mode: str | None,
    group_key: str | None,
    now: datetime,
) -> list[DraftGroup]:
    rows = (
        await db.execute(
            _LATEST,
            {
                "market": market,
                "account_mode": account_mode,
                "group_key": group_key,
            },
        )
    ).all()
    draft_rows: dict[str, dict[str, Any]] = {}
    events: dict[str, list[StoredEvent]] = {}
    order: list[str] = []
    for row in rows:
        data = _row_dict(row)
        draft_key = data["draft_key"]
        if draft_key not in draft_rows:
            draft_rows[draft_key] = data
            order.append(draft_key)
        if data.get("event_kind") is not None:
            events.setdefault(draft_key, []).append(
                _event_view(
                    {
                        "kind": data["event_kind"],
                        "actor": data["event_actor"],
                        "reason": data["event_reason"],
                        "created_at": data["event_at"],
                    }
                )
            )
    grouped: dict[str, list[StoredVersion]] = {}
    for draft_key in order:
        draft = version_view(
            draft_rows[draft_key], events=events.get(draft_key, ()), now=now
        )
        grouped.setdefault(draft.group_key, []).append(draft)
    return [
        DraftGroup(group_key=key, drafts=tuple(drafts))
        for key, drafts in sorted(grouped.items())
    ]
