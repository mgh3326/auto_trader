"""``us_mover_causes`` — which stored cause, received by a cutoff, explains a US mover (hk 7189).

Read-only. A US mover row is one symbol x session x side that the mover
observation log first captured by the cutoff ``as_of``. Its causes are the stored
events of the same symbol: Benzinga WIIM, Benzinga Pro breaking news and SEC
disclosures (``CAUSE_PAIRS``). Benzinga option activity of the session date is
listed as ``options``.

Cause window: a cause is in the window of its mover's session or the preceding
window, i.e. its provider publish instant lies in
``[session start - CAUSE_LOOKBACK, session end)`` in ET, the session hours coming
from the US calendar (``session_windows.us_window``). A date-only publish time is
placed by its ET date; its late-test lower bound is 00:00 ET of that date.

Cutoff rules:

* a mover is captured only by rows whose first receipt is at or before the cutoff
  (SQL); each (symbol, session, side) is one database aggregate of those rows;
* a cause received after the cutoff is never shown; when its provider time is in
  the window and precedes the cutoff it is counted in ``late_causes``;
* a cause received by the cutoff whose stored row was written after the cutoff is
  unproven: its symbol link and values may have changed (SEC unions tickers into
  ``symbols`` without a revision). It makes its row ``unknown``. The revision log
  is not used to rebuild it: the link cannot be re-derived from the revision
  columns, and no payload is returned.

``cause_state``: ``attributed`` (a cause received by the cutoff and before the
capture), ``unknown`` (a read failed, or an unproven cause is in the window),
``received_after_capture`` (only causes received after the capture), else
``none_received``.

Nothing from a headline, a payload or a broker message is returned.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Final
from zoneinfo import ZoneInfo

from sqlalchemy import and_, or_, select, text, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.symbol import to_db_symbol
from app.models.market_events import MarketEvent, MarketEventRevision
from app.services.retro_v1.envelope import (
    DEFAULT_LIMIT,
    MAX_SOURCE_ROWS,
    UNKNOWN_REASONS,
    RetroReadError,
    Unknowns,
    build_response,
    check_limit,
    check_symbol,
    dec,
    guarded,
    iso,
    make_ref,
    params_digest,
    parse_date,
    read_snapshot,
    safe_code,
)
from app.services.retro_v1.retro_symbol_events import event_ref
from app.services.retro_v1.session_windows import Window, us_window
from app.services.retro_v1.symbol_event_versions import (
    StoredEvent,
    StoredRevision,
    Version,
    resolve_link_outcome,
)

OPERATION: Final = "us_mover_causes"
_ET: Final = ZoneInfo("America/New_York")
#: Request session names to the calendar's US session names.
SESSIONS: Final[dict[str, str]] = {
    "us_pre": "US_PRE",
    "us_regular": "US_REGULAR",
    "us_post": "US_POST",
}
SESSION_ORDER: Final = ("us_pre", "us_regular", "us_post")
SIDES: Final = ("up", "down", "active")
ASSET_TYPES: Final = frozenset(
    {"common_stock", "etf", "leveraged_etf", "right_or_warrant", "unknown"}
)
#: How far before the session start a cause may have been published.
CAUSE_LOOKBACK: Final = timedelta(hours=12)
#: (source, category) pairs that count as causes. A NewsQuantified category is
#: not listed: its name is not in this tree (hk 7188 in flight).
CAUSE_PAIRS: Final = (
    ("benzinga", "wiim"),
    ("benzinga_pro", "breaking_news"),
    ("sec", "disclosure"),
)
OPTION_PAIR: Final = ("benzinga", "option_activity")
CAUSE_STATES: Final = frozenset(
    {"attributed", "received_after_capture", "none_received", "unknown"}
)
#: Cause candidates are read from the day before to the day after.
_DAYS_BEFORE: Final = 2
_DAYS_AFTER: Final = 1
#: One row per (symbol, session, side): the aggregate is done by the database, so
#: the row cap applies to groups, never to raw collector runs. Benzinga Pro rows
#: that the collector marked ``excluded`` are not movers and stay out.
_MOVER_SQL: Final = """
    SELECT symbol,
           split_part(surface, ':', 3) AS session,
           order_type AS side,
           min(first_received_at) AS first_captured_at,
           min(rank) AS best_rank,
           array_agg(DISTINCT source ORDER BY source) AS sources,
           (array_agg(change_rate ORDER BY first_received_at, rank))[1] AS change_rate,
           (array_agg(trade_value ORDER BY first_received_at, rank))[1] AS trade_value,
           (array_agg(asset_type ORDER BY first_received_at, rank))[1] AS asset_type,
           (array_agg(field_reasons ORDER BY first_received_at, rank))[1] AS field_reasons
    FROM public.invest_momentum_event_snapshots
    WHERE market = 'us'
      AND trading_date = :day
      AND first_received_at IS NOT NULL
      AND first_received_at <= :as_of
      AND order_type <> 'excluded'
      AND surface LIKE 'us:%'
      AND (CAST(:symbol AS TEXT) IS NULL OR symbol = :symbol)
      AND (CAST(:session AS TEXT) IS NULL OR split_part(surface, ':', 3) = :session)
      AND (CAST(:side AS TEXT) IS NULL OR order_type = :side)
    GROUP BY symbol, split_part(surface, ':', 3), order_type
    ORDER BY symbol, session, side
    LIMIT :cap
"""


# --------------------------------------------------------------------------
# pure facts and judgement
# --------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class CauseFact:
    """One stored event with its provider publish time and receipt.

    ``provider_at`` is set when the stored precision is second or minute;
    ``provider_date`` when only a date is stored; both ``None`` means the provider
    publish time is not known. ``as_of_known`` is False when the stored row was
    written after the cutoff (its link and values may differ from then).
    """

    source: str
    category: str
    event_ref: str
    received_at: datetime | None
    provider_at: datetime | None
    provider_date: date | None
    precision: str | None
    as_of_known: bool = True


@dataclass(frozen=True, slots=True)
class MoverGroup:
    """One (symbol, session, side) aggregate, computed by the database."""

    symbol: str
    session: str
    side: str
    first_captured_at: datetime
    best_rank: int
    sources: tuple[str, ...]
    change_rate: Any
    trade_value: Any
    asset_type: str | None
    field_reasons: Mapping[str, Any] | None


@dataclass(frozen=True, slots=True)
class Judgement:
    state: str
    #: Causes shown for the row: received by the cutoff, inside the window.
    causes: tuple[CauseFact, ...]
    late_causes: int
    before_capture: tuple[bool, ...]


def _lower_bound(fact: CauseFact) -> datetime | None:
    if fact.provider_at is not None:
        return fact.provider_at
    if fact.provider_date is not None:
        return datetime.combine(fact.provider_date, time(0), tzinfo=_ET)
    return None


def _placed(fact: CauseFact, lo: datetime, hi: datetime) -> bool | None:
    """True/False when the provider time is known; None when it is not."""
    if fact.provider_at is not None:
        return lo <= fact.provider_at < hi
    if fact.provider_date is not None:
        first = lo.astimezone(_ET).date()
        last = (hi - timedelta(microseconds=1)).astimezone(_ET).date()
        return first <= fact.provider_date <= last
    return None


def judge_row(
    *,
    captured_at: datetime,
    window: Window,
    as_of: datetime,
    causes: Sequence[CauseFact],
    read_failed: bool,
    link_unproven: bool = False,
) -> Judgement:
    """Decide ``cause_state`` for one mover row. Pure: no database, no clock.

    ``link_unproven`` is set when a cause of the session date was written after the
    cutoff and its previous symbol is unknown, so this mover may have lost a link.
    """
    if window.start is None or window.end is None:
        return Judgement("unknown", (), 0, ())
    lo = window.start - CAUSE_LOOKBACK
    hi = window.end
    counted: list[CauseFact] = []
    late = 0
    unproven = 0
    for fact in causes:
        placed = _placed(fact, lo, hi)
        if fact.received_at is None:
            # Visibility at the cutoff cannot be decided without a receipt time.
            if placed is not False:
                unproven += 1
            continue
        if fact.received_at > as_of:
            # Not visible at the cutoff. Only the late count depends on the window.
            bound = _lower_bound(fact)
            if placed and bound is not None and bound < as_of:
                late += 1
            continue
        if not fact.as_of_known:
            # Written after the cutoff: its link and as-of placement are unknown
            # (the current placement may differ from the one at the cutoff).
            unproven += 1
            continue
        if placed is None:
            unproven += 1
            continue
        if not placed:
            continue
        counted.append(fact)
    counted.sort(key=lambda f: (f.received_at, f.event_ref))
    before = tuple(f.received_at < captured_at for f in counted)
    if any(before):
        state = "attributed"
    elif unproven or read_failed or link_unproven:
        state = "unknown"
    elif counted:
        state = "received_after_capture"
    else:
        state = "none_received"
    return Judgement(state, tuple(counted), late, before)


def cause_fact(row: Any, as_of: datetime) -> CauseFact:
    """The stored provider time and receipt of one event, read against the cutoff."""
    at: datetime | None = None
    day: date | None = None
    precision: str | None = None
    if row.published_precision in ("second", "minute") and row.published_at:
        at, precision = row.published_at, row.published_precision
    elif row.published_precision == "date" and row.published_date is not None:
        day, precision = row.published_date, "date"
    elif row.provider_created_at is not None:
        at, precision = row.provider_created_at, "second"
    return CauseFact(
        source=row.source,
        category=row.category,
        event_ref=event_ref(row.event_uuid),
        received_at=row.first_received_at,
        provider_at=at,
        provider_date=day,
        precision=precision,
        as_of_known=row.updated_at is None or row.updated_at <= as_of,
    )


def _publish_fields(fact: CauseFact) -> dict[str, Any]:
    """Provider publish time with its precision; absent keys when unknown."""
    out: dict[str, Any] = {"published_precision": fact.precision}
    if fact.provider_at is not None:
        out["published_at"] = iso(fact.provider_at)
    elif fact.provider_date is not None:
        out["published_date"] = fact.provider_date.isoformat()
    return out


def _cause_item(fact: CauseFact, before: bool) -> dict[str, Any]:
    item: dict[str, Any] = {
        "source": fact.source,
        "category": fact.category,
        "event_ref": fact.event_ref,
        "first_received_at": iso(fact.received_at),
        "received_before_capture": before,
    }
    item.update(_publish_fields(fact))
    return item


def _option_item(fact: CauseFact, event_date: date) -> dict[str, Any]:
    item: dict[str, Any] = {
        "category": fact.category,
        "event_ref": fact.event_ref,
        "event_date": event_date.isoformat(),
        "first_received_at": iso(fact.received_at),
    }
    if fact.precision is not None:
        item.update(_publish_fields(fact))
    return item


def parse_session(value: str | None) -> str | None:
    if value is None:
        return None
    if value not in SESSIONS:
        raise RetroReadError("validation_error")
    return value


def parse_side(value: str | None) -> str | None:
    if value is None:
        return None
    if value not in SIDES:
        raise RetroReadError("validation_error")
    return value


def parse_as_of(value: str | None) -> datetime | None:
    """An RFC 3339 UTC cutoff; a pattern match that is not a real instant is invalid."""
    if value is None:
        return None
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z", value
    ):
        raise RetroReadError("validation_error")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise RetroReadError("validation_error") from None
    return parsed.astimezone(UTC)


# --------------------------------------------------------------------------
# reads
# --------------------------------------------------------------------------
def _event_columns() -> tuple[Any, ...]:
    e = MarketEvent
    return (
        e.id,
        e.event_uuid,
        e.source,
        e.category,
        e.source_event_id,
        e.symbol,
        e.symbols,
        e.event_date,
        e.first_received_at,
        e.updated_at,
        e.published_at,
        e.published_date,
        e.published_precision,
        e.provider_created_at,
    )


def _cause_statement(symbols: Sequence[str], day: date) -> Any:
    e = MarketEvent
    pairs = [and_(e.source == s, e.category == c) for s, c in CAUSE_PAIRS]
    return (
        select(*_event_columns())
        .where(
            e.market == "us",
            or_(*pairs),
            or_(e.symbol.in_(list(symbols)), e.symbols.overlap(list(symbols))),
            e.event_date >= day - timedelta(days=_DAYS_BEFORE),
            e.event_date <= day + timedelta(days=_DAYS_AFTER),
        )
        .order_by(e.event_date, e.id)
        .limit(MAX_SOURCE_ROWS)
    )


def _rewritten_statement(day: date, cutoff: datetime) -> Any:
    """Causes received from day-2 00:00 ET to the cutoff whose row was written after it.

    Selected by receipt time, not by event_date or symbol: a revision can move the
    event to another date or symbol, and then neither current filter finds it.
    """
    e = MarketEvent
    pairs = [and_(e.source == s, e.category == c) for s, c in CAUSE_PAIRS]
    lo = datetime.combine(day - timedelta(days=_DAYS_BEFORE), time(0), tzinfo=_ET)
    return (
        select(*_event_columns())
        .where(
            e.market == "us",
            or_(*pairs),
            e.updated_at > cutoff,
            or_(
                e.first_received_at.is_(None),
                and_(e.first_received_at >= lo, e.first_received_at <= cutoff),
            ),
        )
        .order_by(e.id)
        .limit(MAX_SOURCE_ROWS)
    )


def _revision_statement(
    keys: Sequence[tuple[str, str, str, str]], cutoff: datetime
) -> Any:
    """Revisions observed by the cutoff of the given rewritten rows (with payloads)."""
    r = MarketEventRevision
    return (
        select(
            r.source,
            r.category,
            r.market,
            r.source_event_id,
            r.revision_seq,
            r.observed_at,
            r.provider_created_at,
            r.raw_payload_json,
        )
        .where(
            tuple_(r.source, r.category, r.market, r.source_event_id).in_(list(keys)),
            r.observed_at <= cutoff,
        )
        .order_by(r.source, r.category, r.market, r.source_event_id, r.revision_seq)
        .limit(MAX_SOURCE_ROWS)
    )


def _stored_event(row: Any) -> StoredEvent:
    return StoredEvent(
        id=row.id,
        event_uuid=row.event_uuid,
        source=row.source,
        category=row.category,
        market="us",
        source_event_id=row.source_event_id,
        source_url=None,
        symbol=row.symbol,
        symbols=tuple(row.symbols) if row.symbols else None,
        event_date=row.event_date,
        status=None,
        first_received_at=row.first_received_at,
        updated_at=row.updated_at,
        published_at=row.published_at,
        published_date=row.published_date,
        published_precision=row.published_precision,
    )


def _as_of_fact(
    row: Any, version: Version, revisions: Sequence[StoredRevision]
) -> CauseFact:
    """The cause as the resolved version shows it; the publish time must be proven."""
    publication = version.publication
    at: datetime | None = None
    day: date | None = None
    precision: str | None = None
    if publication.precision in ("second", "minute") and publication.at is not None:
        at, precision = publication.at, publication.precision
    elif publication.precision == "date" and publication.day is not None:
        day, precision = publication.day, "date"
    else:
        rev = next(
            (r for r in revisions if r.revision_seq == version.version_seq), None
        )
        if rev is not None and rev.provider_created_at is not None:
            at, precision = rev.provider_created_at, "second"
    return CauseFact(
        source=row.source,
        category=row.category,
        event_ref=event_ref(row.event_uuid),
        received_at=row.first_received_at,
        provider_at=at,
        provider_date=day,
        precision=precision,
        as_of_known=True,
    )


async def _no_rows() -> list[Any]:
    return []


def _option_statement(symbols: Sequence[str], day: date) -> Any:
    e = MarketEvent
    return (
        select(*_event_columns())
        .where(
            e.market == "us",
            e.source == OPTION_PAIR[0],
            e.category == OPTION_PAIR[1],
            or_(e.symbol.in_(list(symbols)), e.symbols.overlap(list(symbols))),
            e.event_date == day,
        )
        .order_by(e.id)
        .limit(MAX_SOURCE_ROWS)
    )


async def _rows(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[Any]:
    return list((await session.execute(text(sql), params)).mappings().all())


async def _select(session: AsyncSession, statement: Any) -> list[Any]:
    return list((await session.execute(statement)).all())


def _groups(found: Sequence[Mapping[str, Any]]) -> tuple[list[MoverGroup], bool]:
    """Typed groups from the database aggregate; a malformed key is skipped."""
    groups: list[MoverGroup] = []
    malformed = False
    for row in found:
        session, side = row["session"], row["side"]
        if session not in SESSIONS or side not in SIDES:
            malformed = True
            continue
        groups.append(
            MoverGroup(
                symbol=str(row["symbol"]),
                session=session,
                side=side,
                first_captured_at=row["first_captured_at"],
                best_rank=int(row["best_rank"]),
                sources=tuple(sorted(str(s) for s in row["sources"] or ())),
                change_rate=row["change_rate"],
                trade_value=row["trade_value"],
                asset_type=row["asset_type"],
                field_reasons=row["field_reasons"],
            )
        )
    return groups, malformed


def _hints(group: MoverGroup) -> dict[str, str]:
    """Closed reasons for null stored values, from the capture's own codes."""
    reasons = group.field_reasons if isinstance(group.field_reasons, Mapping) else {}
    code = safe_code(reasons.get("change_rate"), fallback=None)
    return {"change_rate": code if code in UNKNOWN_REASONS else "missing_data"}


_CURSOR_RE: Final = re.compile(r"o(\d{1,9})a(\d{1,18})-([0-9a-f]{8})")
_EPOCH: Final = datetime(1970, 1, 1, tzinfo=UTC)


def _encode_paged_cursor(offset: int, cutoff: datetime, digest: str) -> str:
    micros = (cutoff - _EPOCH) // timedelta(microseconds=1)
    return f"o{offset}a{micros}-{digest}"


def _decode_paged_cursor(
    cursor: str | None, digest: str
) -> tuple[int, datetime | None]:
    """(offset, pinned cutoff) from a cursor of this listing; (0, None) without one."""
    if cursor is None:
        return 0, None
    match = _CURSOR_RE.fullmatch(cursor)
    if not match or match.group(3) != digest:
        raise RetroReadError("validation_error")
    try:
        pinned = _EPOCH + timedelta(microseconds=int(match.group(2)))
    except OverflowError:
        raise RetroReadError("validation_error") from None
    return int(match.group(1)), pinned


async def read_us_mover_causes(
    session: AsyncSession,
    *,
    date: Any,
    as_of: str | None = None,
    symbol: str | None = None,
    session_name: str | None = None,
    side: str | None = None,
    limit: int = DEFAULT_LIMIT,
    cursor: str | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """Contract ``us_mover_causes``: one row per mover captured by the cutoff.

    ``session`` arrives as ``session_name``: the router renames it because the
    first positional argument is the database session.
    """
    if extra:
        raise RetroReadError("validation_error")
    check_limit(limit)
    day = parse_date(date)
    cutoff = parse_as_of(as_of)
    chosen_session = parse_session(session_name)
    chosen_side = parse_side(side)
    db_symbol = None
    if symbol is not None:
        db_symbol = to_db_symbol(check_symbol(symbol).upper())
    generated_at = datetime.now(UTC)
    if cutoff is not None and cutoff > generated_at:
        # A future cutoff cannot give a stable answer: later rows may still arrive.
        raise RetroReadError("validation_error")
    digest = params_digest(
        op=OPERATION,
        day=day,
        symbol=db_symbol or "",
        session=chosen_session or "",
        side=chosen_side or "",
    )
    offset, cursor_cutoff = _decode_paged_cursor(cursor, digest)
    if cursor_cutoff is not None and cursor_cutoff > generated_at:
        # A forged or edited cursor cannot move the cutoff into the future either.
        raise RetroReadError("validation_error")
    if cursor_cutoff is not None and cutoff is not None and cursor_cutoff != cutoff:
        # The cursor pins the cutoff of its first page; a different as_of is another listing.
        raise RetroReadError("validation_error")
    # The cutoff is resolved once per listing and carried in the cursor, so the
    # default (generation time) cannot move between pages.
    cutoff_value = cursor_cutoff or cutoff or generated_at
    unknowns = Unknowns()
    complete = True
    rows: list[tuple[dict[str, Any], dict[str, str]]] = []
    captured_times: list[datetime] = []
    async with read_snapshot(session):
        found, movers_ok = await guarded(
            session,
            unknowns,
            "source.movers",
            lambda: _rows(
                session,
                _MOVER_SQL,
                {
                    "day": day,
                    "as_of": cutoff_value,
                    "symbol": db_symbol,
                    "session": chosen_session,
                    "side": chosen_side,
                    "cap": MAX_SOURCE_ROWS,
                },
            ),
            [],
        )
        complete &= movers_ok
        if movers_ok and len(found) >= MAX_SOURCE_ROWS:
            unknowns.note("source.movers", "incomplete_evidence")
            complete = False
        groups, malformed = _groups(found)
        # The database applies these filters too; the reader does not trust that alone.
        groups = [
            g
            for g in groups
            if (db_symbol is None or g.symbol == db_symbol)
            and (chosen_session is None or g.session == chosen_session)
            and (chosen_side is None or g.side == chosen_side)
        ]
        if malformed:
            unknowns.note("source.movers", "incomplete_evidence")
            complete = False
        symbols = sorted({g.symbol for g in groups})

        causes_by_symbol: dict[str, list[CauseFact]] = {}
        options_by_symbol: dict[str, list[CauseFact]] = {}
        read_failed = False
        link_unproven = False
        if symbols:
            cause_rows, causes_ok = await guarded(
                session,
                unknowns,
                "source.causes",
                lambda: _select(session, _cause_statement(symbols, day)),
                [],
            )
            read_failed = not causes_ok
            complete &= causes_ok
            rewritten_rows, rewritten_ok = await guarded(
                session,
                unknowns,
                "source.rewritten_causes",
                lambda: _select(session, _rewritten_statement(day, cutoff_value)),
                [],
            )
            read_failed = read_failed or not rewritten_ok
            complete &= rewritten_ok
            if rewritten_ok and len(rewritten_rows) >= MAX_SOURCE_ROWS:
                unknowns.note("source.rewritten_causes", "incomplete_evidence")
                complete = False
                read_failed = True
            rewritten_keys = [
                (r.source, r.category, r.market, r.source_event_id)
                for r in rewritten_rows
                if r.source_event_id
            ]
            revision_rows, revisions_ok = await guarded(
                session,
                unknowns,
                "source.rewritten_revisions",
                lambda: (
                    _select(session, _revision_statement(rewritten_keys, cutoff_value))
                    if rewritten_keys
                    else _no_rows()
                ),
                [],
            )
            if revisions_ok and len(revision_rows) >= MAX_SOURCE_ROWS:
                unknowns.note("source.rewritten_revisions", "incomplete_evidence")
                complete = False
                revisions_ok = False
            revisions_by_key: dict[tuple[str, str, str, str], list[StoredRevision]] = {}
            for r in revision_rows if revisions_ok else []:
                revisions_by_key.setdefault(
                    (r.source, r.category, r.market, r.source_event_id), []
                ).append(
                    StoredRevision(
                        revision_seq=r.revision_seq,
                        observed_at=r.observed_at,
                        provider_created_at=r.provider_created_at,
                        raw_payload=r.raw_payload_json,
                    )
                )
            movers = frozenset(symbols)
            rewritten_ids: set[int] = set()
            for row in rewritten_rows:
                rewritten_ids.add(row.id)
                if (row.source, row.category) not in CAUSE_PAIRS:
                    continue
                key = (row.source, row.category, "us", row.source_event_id)
                revs = revisions_by_key.get(key, [])
                if not revisions_ok and row.source_event_id:
                    outcome, version = "unproven", None
                else:
                    outcome, version = resolve_link_outcome(
                        _stored_event(row), revs, cutoff_value, movers
                    )
                if outcome == "version" and version is not None:
                    fact = _as_of_fact(row, version, revs)
                    if fact.precision is None or fact.received_at is None:
                        link_unproven = True
                        continue
                    for sym in set(version.symbols or ()) & movers:
                        causes_by_symbol.setdefault(sym, []).append(fact)
                elif outcome == "unproven":
                    link_unproven = True
            if causes_ok and len(cause_rows) >= MAX_SOURCE_ROWS:
                unknowns.note("source.causes", "incomplete_evidence")
                complete = False
                read_failed = True
            option_rows, options_ok = await guarded(
                session,
                unknowns,
                "source.options",
                lambda: _select(session, _option_statement(symbols, day)),
                [],
            )
            complete &= options_ok
            options_incomplete = not options_ok
            if options_ok and len(option_rows) >= MAX_SOURCE_ROWS:
                unknowns.note("source.options", "incomplete_evidence")
                complete = False
                options_incomplete = True

            for row in cause_rows:
                if (row.source, row.category) not in CAUSE_PAIRS:
                    continue
                if row.id in rewritten_ids:
                    # Resolved above against the cutoff, by id: the current row is not used.
                    continue
                fact = cause_fact(row, cutoff_value)
                for sym in {row.symbol, *(row.symbols or ())} & set(symbols):
                    causes_by_symbol.setdefault(sym, []).append(fact)
            for row in option_rows:
                if (row.source, row.category) != OPTION_PAIR or row.event_date != day:
                    continue
                fact = cause_fact(row, cutoff_value)
                if fact.received_at is None:
                    options_incomplete = True
                    continue
                if fact.received_at > cutoff_value:
                    continue
                if not fact.as_of_known:
                    options_incomplete = True
                    continue
                for sym in {row.symbol, *(row.symbols or ())} & set(symbols):
                    options_by_symbol.setdefault(sym, []).append(fact)
            if options_incomplete:
                unknowns.note("source.options", "incomplete_evidence")

        for group in groups:
            window = us_window(SESSIONS[group.session], day)
            captured_times.append(group.first_captured_at)
            judged = judge_row(
                captured_at=group.first_captured_at,
                window=window,
                as_of=cutoff_value,
                causes=causes_by_symbol.get(group.symbol, []),
                read_failed=read_failed,
                link_unproven=link_unproven,
            )
            options = sorted(
                options_by_symbol.get(group.symbol, []),
                key=lambda f: (f.received_at, f.event_ref),
            )
            hints = _hints(group)
            if group.asset_type not in ASSET_TYPES:
                hints["asset_type"] = "missing_data"
            if window.start is None:
                hints["cause_window_start"] = "missing_data"
                hints["cause_window_end"] = "missing_data"
            row: dict[str, Any] = {
                "market": "us",
                "symbol": group.symbol,
                "session": group.session,
                "side": group.side,
                "mover_ref": make_ref(
                    "mover",
                    f"{day.isoformat()}|{group.session}|{group.side}|{group.symbol}",
                ),
                "first_captured_at": iso(group.first_captured_at),
                "sources": list(group.sources),
                "best_rank": group.best_rank,
                "change_rate": dec(group.change_rate),
                "dollar_volume": dec(group.trade_value),
                "asset_type": group.asset_type
                if group.asset_type in ASSET_TYPES
                else None,
                "cause_window_start": iso(
                    window.start - CAUSE_LOOKBACK if window.start else None
                ),
                "cause_window_end": iso(window.end),
                "cause_state": judged.state,
                "late_causes": judged.late_causes,
                "causes": [
                    _cause_item(f, b)
                    for f, b in zip(judged.causes, judged.before_capture, strict=True)
                ],
                "options": [_option_item(f, day) for f in options],
            }
            rows.append((row, hints))

    rows.sort(
        key=lambda item: (
            SESSION_ORDER.index(item[0]["session"]),
            SIDES.index(item[0]["side"]),
            item[0]["symbol"],
        )
    )
    total = len(rows) if complete else None
    response = build_response(
        as_of=generated_at,
        data_as_of=max(captured_times, default=None),
        rows=rows,
        total=total,
        limit=limit,
        cursor=cursor,
        digest=digest,
        offset=offset,
        unknowns=unknowns,
    )
    if response["next_cursor"] is not None:
        response["next_cursor"] = _encode_paged_cursor(
            offset + len(response["data"]), cutoff_value, digest
        )
    response["rule_parameters"] = {
        "session_date": day.isoformat(),
        "as_of_cutoff": iso(cutoff_value),
        "cause_lookback_hours": int(CAUSE_LOOKBACK.total_seconds() // 3600),
    }
    return response


__all__ = [
    "ASSET_TYPES",
    "CAUSE_LOOKBACK",
    "CAUSE_PAIRS",
    "CauseFact",
    "Judgement",
    "MoverGroup",
    "cause_fact",
    "judge_row",
    "read_us_mover_causes",
]
