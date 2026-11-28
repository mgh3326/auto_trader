"""``us_mover_causes`` — which stored cause, received by a cutoff, explains a US mover (hk 7189).

Read-only. A US mover row is one symbol x session x side that the mover
observation log first captured by ``as_of``. Its causes are the stored events
for the same symbol: Benzinga WIIM, Benzinga Pro breaking news and SEC
disclosures (``CAUSE_PAIRS``); Benzinga option activity of the session date is
listed as ``options``.

Cause window (the rule the contract states): a cause is in the window of its
mover's session, or the preceding window, i.e. the provider publish instant is
in ``[session start - CAUSE_LOOKBACK, session end)`` in ET. A cause published
only as a date is placed by its date (ET) and its lower bound for the late test
is 00:00 ET of that date. The session hours come from the broker-independent
US calendar in ``session_windows.us_window``; a session whose hours are unknown
gives ``cause_state=unknown``.

Cutoff rules:

* a cause is shown only when its first receipt is at or before ``as_of``;
* a cause whose provider time is in the window and that was received after
  ``as_of`` is excluded and counted in ``late_causes`` when its provider lower
  bound precedes ``as_of``;
* the values of a cause written after ``as_of`` come from the revision that was
  current at ``as_of`` (its ``provider_created_at``); when no such revision
  exists the cause cannot be placed and it makes the row ``unknown``;
* the symbol link is read from the current row (the same stated limit as
  ``retro_symbol_events``: a later revision that moved the event to another
  symbol is not listed for an earlier ``as_of``).

``cause_state`` is decided in this order: ``attributed`` (a cause received by
``as_of`` and before the capture), ``unknown`` (a read failed or a cause in the
window cannot be placed or received-timed), ``received_after_capture`` (only
causes received after the capture), else ``none_received``.

Nothing from a headline, a payload or a broker message is returned: refs and
closed codes only.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Final
from zoneinfo import ZoneInfo

from sqlalchemy import and_, or_, select, text, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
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
    decode_cursor,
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
#: Symbol-date candidates are read from the day before to the day after.
_DAYS_BEFORE: Final = 2
_DAYS_AFTER: Final = 1
_SURFACE_PARTS: Final = 4
_MOVER_SQL: Final = """
    SELECT symbol, surface, order_type, rank, change_rate, trade_value,
           asset_type, source, first_received_at, field_reasons
    FROM public.invest_momentum_event_snapshots
    WHERE market = 'us'
      AND trading_date = :day
      AND first_received_at IS NOT NULL
      AND first_received_at <= :as_of
      AND order_type <> 'excluded'
      AND surface LIKE 'us:%'
      AND (CAST(:symbol AS TEXT) IS NULL OR symbol = :symbol)
      AND (CAST(:benzinga_pro AS BOOLEAN) OR source <> 'benzinga_pro')
    ORDER BY symbol, surface, first_received_at, rank
    LIMIT :cap
"""


# --------------------------------------------------------------------------
# pure facts and judgement
# --------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class CauseFact:
    """One stored event, resolved to the values known at the cutoff.

    ``provider_at`` is set when the stored precision is second or minute;
    ``provider_date`` when only a date is stored. Both ``None`` means the
    provider publish time is not known as of the cutoff.
    """

    source: str
    category: str
    event_ref: str
    received_at: datetime | None
    provider_at: datetime | None
    provider_date: date | None
    precision: str | None


@dataclass(frozen=True, slots=True)
class Capture:
    """One mover snapshot row received at or before the cutoff."""

    source: str
    rank: int
    change_rate: Any
    trade_value: Any
    asset_type: str | None
    field_reasons: Mapping[str, Any] | None
    first_received_at: datetime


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
) -> Judgement:
    """Decide ``cause_state`` for one mover row. Pure: no database, no clock."""
    if window.start is None or window.end is None:
        return Judgement("unknown", (), 0, ())
    lo = window.start - CAUSE_LOOKBACK
    hi = window.end
    counted: list[CauseFact] = []
    late = 0
    unproven = 0
    for fact in causes:
        placed = _placed(fact, lo, hi)
        if placed is None:
            unproven += 1
            continue
        if not placed:
            continue
        if fact.received_at is None:
            unproven += 1
            continue
        if fact.received_at > as_of:
            bound = _lower_bound(fact)
            if bound is not None and bound < as_of:
                late += 1
            continue
        counted.append(fact)
    counted.sort(key=lambda f: (f.received_at, f.event_ref))
    before = tuple(f.received_at < captured_at for f in counted)
    if any(before):
        state = "attributed"
    elif read_failed or unproven:
        state = "unknown"
    elif counted:
        state = "received_after_capture"
    else:
        state = "none_received"
    return Judgement(state, tuple(counted), late, before)


def cause_facts(row: Any, revisions: Sequence[Any], as_of: datetime) -> CauseFact:
    """Resolve one stored event to its values at ``as_of`` (pure, no I/O).

    A row not written after the cutoff is its own version. A row written after
    it uses the latest revision observed at or before the cutoff; without one the
    cause has no provable provider time.
    """
    ref = event_ref(row.event_uuid)
    received = row.first_received_at
    unproven = CauseFact(row.source, row.category, ref, received, None, None, None)
    if row.updated_at is not None and row.updated_at <= as_of:
        if row.published_precision in ("second", "minute") and row.published_at:
            instant = row.published_at
            return CauseFact(
                row.source,
                row.category,
                ref,
                received,
                instant,
                None,
                row.published_precision,
            )
        if row.published_precision == "date" and row.published_date is not None:
            return CauseFact(
                row.source,
                row.category,
                ref,
                received,
                None,
                row.published_date,
                "date",
            )
        if row.provider_created_at is not None:
            return CauseFact(
                row.source,
                row.category,
                ref,
                received,
                row.provider_created_at,
                None,
                "second",
            )
        return unproven
    known = [r for r in revisions if r.observed_at <= as_of]
    if not known:
        return unproven
    as_of_revision = max(known, key=lambda r: r.revision_seq)
    if as_of_revision.provider_created_at is None:
        return unproven
    return CauseFact(
        row.source,
        row.category,
        ref,
        received,
        as_of_revision.provider_created_at,
        None,
        "second",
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
    if value is None:
        return None
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z", value
    ):
        raise RetroReadError("validation_error")
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)


def split_surface(surface: str) -> tuple[str, str] | None:
    """``us:<source>:<session>:<side>`` -> (session, side) or None when malformed."""
    parts = surface.split(":")
    if len(parts) != _SURFACE_PARTS or parts[0] != "us":
        return None
    session = parts[2]
    if session not in SESSIONS:
        return None
    return session, parts[3]


# --------------------------------------------------------------------------
# reads
# --------------------------------------------------------------------------
def _candidate_statement(symbols: Sequence[str], day: date) -> Any:
    e = MarketEvent
    pairs = [
        and_(e.source == s, e.category == c) for s, c in (*CAUSE_PAIRS, OPTION_PAIR)
    ]
    return (
        select(
            e.id,
            e.event_uuid,
            e.source,
            e.category,
            e.market,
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


def _revision_statement(
    keys: Sequence[tuple[str, str, str, str]], as_of: datetime
) -> Any:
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
        )
        .where(
            tuple_(r.source, r.category, r.market, r.source_event_id).in_(list(keys)),
            r.observed_at <= as_of,
        )
        .order_by(r.source, r.category, r.market, r.source_event_id, r.revision_seq)
        .limit(MAX_SOURCE_ROWS)
    )


async def _rows(session: AsyncSession, sql: str, params: dict[str, Any]) -> list[Any]:
    statement = text(sql)
    return list((await session.execute(statement, params)).mappings().all())


@dataclass(slots=True)
class _Group:
    symbol: str
    session: str
    side: str
    captures: list[Capture]


def _groups(found: Iterable[Mapping[str, Any]]) -> tuple[list[_Group], bool]:
    """Group snapshot rows per symbol x session x side; malformed surfaces skip."""
    table: dict[tuple[str, str, str], _Group] = {}
    malformed = False
    for row in found:
        parsed = split_surface(str(row["surface"]))
        if parsed is None or row["order_type"] != parsed[1]:
            malformed = True
            continue
        session, side = parsed
        if side not in SIDES:
            malformed = True
            continue
        key = (str(row["symbol"]), session, side)
        group = table.setdefault(key, _Group(*key, captures=[]))
        group.captures.append(
            Capture(
                source=str(row["source"]),
                rank=int(row["rank"]),
                change_rate=row["change_rate"],
                trade_value=row["trade_value"],
                asset_type=row["asset_type"],
                field_reasons=row["field_reasons"],
                first_received_at=row["first_received_at"],
            )
        )
    return list(table.values()), malformed


def _row_hints(capture: Capture) -> dict[str, str]:
    """Closed reasons for a null stored value, taken from the capture's own codes."""
    hints: dict[str, str] = {}
    reasons = capture.field_reasons or {}
    if isinstance(reasons, Mapping):
        for name in ("change_rate",):
            code = safe_code(reasons.get(name), fallback=None)
            hints[name] = code if code in UNKNOWN_REASONS else "missing_data"
    return hints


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
    """Contract ``us_mover_causes``: one row per mover that was captured by ``as_of``.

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
        db_symbol = to_db_symbol(check_symbol(symbol))
    digest = params_digest(
        op=OPERATION,
        day=day,
        as_of=cutoff.isoformat() if cutoff else "",
        symbol=db_symbol or "",
        session=chosen_session or "",
        side=chosen_side or "",
    )
    offset = decode_cursor(cursor, digest)
    unknowns = Unknowns()
    async with read_snapshot(session):
        generated_at = datetime.now(UTC)
        as_of_value = cutoff or generated_at
        mover_found, movers_ok = await guarded(
            session,
            unknowns,
            "source.movers",
            lambda: _rows(
                session,
                _MOVER_SQL,
                {
                    "day": day,
                    "as_of": as_of_value,
                    "symbol": db_symbol,
                    "benzinga_pro": bool(
                        settings.SESSION_MINUTES_BENZINGA_PRO_MOVERS_ENABLED
                    ),
                    "cap": MAX_SOURCE_ROWS,
                },
            ),
            [],
        )
        complete = movers_ok
        if movers_ok and len(mover_found) >= MAX_SOURCE_ROWS:
            unknowns.note("source.movers", "incomplete_evidence")
            complete = False
        groups, malformed = _groups(mover_found)
        if malformed:
            unknowns.note("source.movers", "incomplete_evidence")
        groups = [
            g
            for g in groups
            if (db_symbol is None or g.symbol == db_symbol)
            and (chosen_session is None or g.session == chosen_session)
            and (chosen_side is None or g.side == chosen_side)
        ]
        symbols = sorted({g.symbol for g in groups})

        causes_by_symbol: dict[str, list[CauseFact]] = {}
        options_by_symbol: dict[str, list[CauseFact]] = {}
        options_incomplete = False
        read_failed = False
        if symbols:
            candidates, candidates_ok = await guarded(
                session,
                unknowns,
                "source.causes",
                lambda: _candidates(session, symbols, day),
                [],
            )
            read_failed = not candidates_ok
            if candidates_ok and len(candidates) >= MAX_SOURCE_ROWS:
                unknowns.note("source.causes", "incomplete_evidence")
                complete = False
                read_failed = True
            keys = [
                (r.source, r.category, r.market, r.source_event_id)
                for r in candidates
                if r.source_event_id
            ]
            revisions, revisions_ok = await guarded(
                session,
                unknowns,
                "source.event_revisions",
                lambda: _revisions(session, keys, as_of_value),
                [],
            )
            read_failed = read_failed or not revisions_ok
            by_key: dict[tuple[str, str, str, str], list[Any]] = {}
            for r in revisions:
                by_key.setdefault(
                    (r.source, r.category, r.market, r.source_event_id), []
                ).append(r)
            for row in candidates:
                key = (row.source, row.category, row.market, row.source_event_id)
                fact = cause_facts(row, by_key.get(key, []), as_of_value)
                linked = {row.symbol, *(row.symbols or ())} & set(symbols)
                for sym in linked:
                    if (row.source, row.category) == OPTION_PAIR:
                        if row.event_date != day or fact.received_at is None:
                            continue
                        if fact.received_at > as_of_value:
                            continue
                        if (
                            row.updated_at is not None
                            and row.updated_at > as_of_value
                            and fact.precision is None
                        ):
                            # written after the cutoff, no as-of version proven
                            options_incomplete = True
                            continue
                        options_by_symbol.setdefault(sym, []).append(fact)
                    else:
                        causes_by_symbol.setdefault(sym, []).append(fact)
        if options_incomplete:
            unknowns.note("source.options", "incomplete_evidence")

        rows = []
        captured_times: list[datetime] = []
        for group in groups:
            first = min(group.captures, key=lambda c: (c.first_received_at, c.rank))
            captured_at = first.first_received_at
            captured_times.append(captured_at)
            window = us_window(SESSIONS[group.session], day)
            judged = judge_row(
                captured_at=captured_at,
                window=window,
                as_of=as_of_value,
                causes=causes_by_symbol.get(group.symbol, []),
                read_failed=read_failed,
            )
            options = sorted(
                options_by_symbol.get(group.symbol, []),
                key=lambda f: (f.received_at, f.event_ref),
            )
            hints: dict[str, str] = _row_hints(first)
            row: dict[str, Any] = {
                "market": "us",
                "symbol": group.symbol,
                "session": group.session,
                "side": group.side,
                "mover_ref": make_ref(
                    "mover",
                    f"{day.isoformat()}|{group.session}|{group.side}|{group.symbol}",
                ),
                "first_captured_at": iso(captured_at),
                "sources": sorted({c.source for c in group.captures}),
                "best_rank": min(c.rank for c in group.captures),
                "change_rate": dec(first.change_rate),
                "dollar_volume": dec(first.trade_value),
                "asset_type": first.asset_type
                if first.asset_type in ASSET_TYPES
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
            if first.asset_type not in ASSET_TYPES:
                hints.setdefault("asset_type", "missing_data")
            if window.start is None:
                hints["cause_window_start"] = "missing_data"
                hints["cause_window_end"] = "missing_data"
            rows.append((row, hints))

    rows.sort(
        key=lambda item: (
            SESSION_ORDER.index(item[0]["session"]),
            SIDES.index(item[0]["side"]),
            item[0]["symbol"],
        )
    )
    data_as_of = max(captured_times, default=None)
    total = len(rows) if complete else None
    response = build_response(
        as_of=as_of_value,
        data_as_of=data_as_of,
        rows=rows,
        total=total,
        limit=limit,
        cursor=cursor,
        digest=digest,
        offset=offset,
        unknowns=unknowns,
    )
    response["rule_parameters"] = {
        "session_date": day.isoformat(),
        "cause_lookback_hours": int(CAUSE_LOOKBACK.total_seconds() // 3600),
    }
    return response


async def _candidates(
    session: AsyncSession, symbols: Sequence[str], day: date
) -> list[Any]:
    return list((await session.execute(_candidate_statement(symbols, day))).all())


async def _revisions(
    session: AsyncSession,
    keys: Sequence[tuple[str, str, str, str]],
    as_of: datetime,
) -> list[Any]:
    if not keys:
        return []
    return list((await session.execute(_revision_statement(keys, as_of))).all())


__all__ = [
    "ASSET_TYPES",
    "CAUSE_LOOKBACK",
    "CAUSE_PAIRS",
    "CAUSE_STATES",
    "CauseFact",
    "Judgement",
    "cause_facts",
    "judge_row",
    "read_us_mover_causes",
]
