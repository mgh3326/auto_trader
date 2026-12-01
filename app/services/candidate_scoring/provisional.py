"""Provisional scoring factors (hk 7856, hk 7900): data read for judgment, not yet validated.

Three sources that were verification-only now feed the buy and sell scores at
half weight until hk 7858 validates them over 20 stored sessions:

- ``rsi_5m``: the 5-minute RSI(14) of the latest closed bucket from the hk 7790
  store (``research.kr_rsi_5m``). KR only. Only that bucket decides: if its row
  was received or stored at/after the cutoff the factor is unused
  (``time_unproven``), never filled from an earlier bucket.
- ``sector_strength``: the symbol's industry strength from the hk 7325 view,
  computed from bars stored and settled strictly before the cutoff. A market
  that fails the coverage gate yields no value at all.
- ``event_direction``: the hk 7859 point-in-time event direction (Toss AI ->
  analyst action -> earnings result). Missing is ``not_collected``; an explicit
  neutral is a used value 0.

``intraday_investor_flow`` (hk 7826/7827) is a declared slot with no reader
yet: it always reports ``not_collected`` and never a zero.

Every read is point in time: the cutoff must be strictly after both the
observation instant and its storage instant. Each reader also reports, per
symbol it could not answer for, one reason from the closed set
``UNUSED_REASONS`` so every scored row can say why a provisional factor did
not count.
"""

from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Literal
from zoneinfo import ZoneInfo

from sqlalchemy import bindparam, text
from sqlalchemy.exc import DBAPIError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.candidate_scoring.event_direction import (
    SOURCE_BENZINGA_ANALYST,
    SOURCE_NAVER_ANALYST,
    SOURCE_TOSS_AI,
    event_direction,
)
from app.services.candidate_scoring.ranking import Observation

KST = ZoneInfo("Asia/Seoul")
RSI_5M_SOURCE = "research.kr_rsi_5m"
SECTOR_SOURCE = "invest_sector_strength"
EVENT_DIRECTION_SOURCE = "candidate_scoring.event_direction"
FACTOR_SOURCES: dict[str, str] = {
    "rsi_5m": RSI_5M_SOURCE,
    "sector_strength": SECTOR_SOURCE,
    "event_direction": EVENT_DIRECTION_SOURCE,
}
# Declared factor slots whose source tables do not exist yet.
PENDING_FACTORS: dict[str, str] = {
    "intraday_investor_flow": "intraday_investor_flow",
}
# Markets where a factor's source can answer for a symbol (pending slots
# included: they would answer there once their reader lands).
FACTOR_MARKETS: dict[str, frozenset[str]] = {
    "rsi_5m": frozenset({"kr"}),
    "sector_strength": frozenset({"kr", "us"}),
    "event_direction": frozenset({"kr", "us"}),
    "intraday_investor_flow": frozenset({"kr"}),
}

# Why a provisional factor did not count on one scored row (hk 7900).
UnusedReason = Literal["not_collected", "time_unproven", "stale", "not_applicable"]
UNUSED_REASONS: tuple[UnusedReason, ...] = (
    "not_collected",
    "time_unproven",
    "stale",
    "not_applicable",
)
# Board label for a provisional factor that entered the score.
USED_LABEL = "점수 반영 · 미검증"

# event_direction source -> the label stored on the row.
EVENT_DIRECTION_LABELS: dict[str, str] = {
    SOURCE_TOSS_AI: "toss_ai",
    SOURCE_BENZINGA_ANALYST: "analyst_action",
    SOURCE_NAVER_ANALYST: "analyst_action",
}

_UNDEFINED_TABLE = "42P01"
# research_candles.rsi_5m buckets are five minutes wide; a bucket is only a
# usable observation once it has closed before the cutoff.
BUCKET_WIDTH = timedelta(minutes=5)
# Rows older than this are not read; a symbol without any is not collected.
RSI_5M_LOOKBACK = timedelta(days=14)
# A sector view whose latest settled session ended longer than this before the
# cutoff is stale: a broken bar sync must not keep an old ranking in the score.
SECTOR_MAX_AGE = timedelta(days=7)

# The latest closed bucket per symbol (any day inside the lookback, so a
# previous-day bucket reads as stale rather than not collected) and every row
# stored for that bucket -- including rows written after the cutoff, which make
# the bucket inadmissible instead of being silently skipped.
_RSI_5M = text("""
    WITH latest AS (
        SELECT symbol, max(bucket_start) AS bucket_start
        FROM research.kr_rsi_5m
        WHERE policy_version = :policy_version AND symbol IN :symbols
          AND bucket_start >= :floor AND bucket_start < :closed_before
        GROUP BY symbol
    )
    SELECT r.symbol, r.venue, r.bucket_start, r.rsi,
           r.first_received_at, r.stored_at
    FROM research.kr_rsi_5m r
    JOIN latest l ON l.symbol = r.symbol AND l.bucket_start = r.bucket_start
    WHERE r.policy_version = :policy_version
    ORDER BY r.symbol, r.venue ASC
""").bindparams(bindparam("symbols", expanding=True))
_RSI_5M_FIRST = text("""
    SELECT min((bucket_start AT TIME ZONE 'Asia/Seoul')::date) AS session
    FROM research.kr_rsi_5m
    WHERE first_received_at < :cutoff AND stored_at < :cutoff
""")


def inapplicable_factors(market: str) -> set[str]:
    """Factor names that cannot answer for ``market``.

    Declared slots without a source are inapplicable everywhere, so they never
    inflate the readiness denominator with evidence that does not exist yet.
    """
    names = set(PENDING_FACTORS)
    names.update(
        name for name, markets in FACTOR_MARKETS.items() if market not in markets
    )
    return names


def _undefined_table(exc: DBAPIError) -> bool:
    original = exc.orig
    return _UNDEFINED_TABLE in {
        getattr(original, "sqlstate", None),
        getattr(original, "pgcode", None),
    }


def _admissible(row: Mapping[str, Any], cutoff: datetime) -> bool:
    """The row existed before the cutoff and its inputs predate the write."""
    start = row["bucket_start"]
    received = row["first_received_at"]
    stored = row["stored_at"]
    if received is None or stored is None:
        return False
    if stored >= cutoff or received >= cutoff or received > stored:
        return False
    return received >= start


def _rsi_value(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        score = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    if not score.is_finite() or not 0 <= score <= 100:
        return None
    return score


def rsi_5m_decisions(
    rows: Sequence[Mapping[str, Any]], cutoff: datetime
) -> tuple[dict[str, Observation], dict[str, UnusedReason]]:
    """Per symbol: the latest closed bucket's RSI, or why it cannot count.

    The deciding bucket is the latest one that closed strictly before the
    cutoff (``bucket_start + 5 minutes < cutoff``). Only its rows can decide:

    - none of its rows was received and stored before the cutoff (or the
      receipts do not fit the write) -> ``time_unproven``; an earlier bucket
      is never used in its place;
    - it is not on the cutoff's KST session day -> ``stale``;
    - the first admissible row (KRX before NTX) has no valid RSI ->
      ``not_collected`` (the store recorded no value for that bucket).

    A symbol with no closed bucket at all gets no entry; callers report it as
    ``not_collected``. ``stored_at`` is when the RSI observation itself was
    appended, which is what makes it knowable; ``first_received_at`` only
    covers the underlying minutes and can precede a late writer run.
    """
    day = cutoff.astimezone(KST).date()
    buckets: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        start = row["bucket_start"]
        if start is None or start + BUCKET_WIDTH >= cutoff:
            continue
        current = buckets.get(row["symbol"])
        if current is None or start > current[0]["bucket_start"]:
            buckets[row["symbol"]] = [row]
        elif start == current[0]["bucket_start"]:
            current.append(row)
    observations: dict[str, Observation] = {}
    reasons: dict[str, UnusedReason] = {}
    for symbol, bucket in buckets.items():
        start = bucket[0]["bucket_start"]
        if start.astimezone(KST).date() != day:
            reasons[symbol] = "stale"
            continue
        admitted = [
            row
            for row in sorted(bucket, key=lambda row: row["venue"])
            if _admissible(row, cutoff)
        ]
        if not admitted:
            reasons[symbol] = "time_unproven"
            continue
        row = admitted[0]
        score = _rsi_value(row["rsi"])
        if score is None:
            reasons[symbol] = "not_collected"
            continue
        observations[symbol] = Observation(
            score, start, row["stored_at"], f"kr_rsi_5m:{row['venue']}"
        )
    return observations, reasons


def rsi_5m_observations(
    rows: Sequence[Mapping[str, Any]], cutoff: datetime
) -> dict[str, Observation]:
    """The admissible values of :func:`rsi_5m_decisions` only."""
    return rsi_5m_decisions(rows, cutoff)[0]


def _symbol_states(
    symbols: Sequence[str],
    used: Mapping[str, str | None],
    reasons: Mapping[str, UnusedReason],
    default: UnusedReason = "not_collected",
) -> dict[str, dict[str, Any]]:
    """Per-symbol reader verdict: a source label if used, else one reason."""
    states: dict[str, dict[str, Any]] = {}
    for symbol in symbols:
        if symbol in used:
            states[symbol] = {"reason": None, "source": used[symbol]}
        else:
            states[symbol] = {"reason": reasons.get(symbol, default), "source": None}
    return states


async def _read_rsi_5m(
    db: AsyncSession, cutoff: datetime, symbols: Sequence[str]
) -> tuple[dict[str, Observation], dict[str, UnusedReason], date | None]:
    from app.services.research_candles.rsi_5m import POLICY_VERSION

    params = {
        "policy_version": POLICY_VERSION,
        "symbols": sorted(symbols),
        "floor": cutoff - RSI_5M_LOOKBACK,
        "closed_before": cutoff - BUCKET_WIDTH,
    }
    rows = (await db.execute(_RSI_5M, params)).mappings().all()
    first = (await db.execute(_RSI_5M_FIRST, {"cutoff": cutoff})).scalar()
    observations, reasons = rsi_5m_decisions(rows, cutoff)
    return observations, reasons, first


def _sector_unused_reason(state: str, reason: str | None) -> UnusedReason:
    # Without a session calendar the settlement of a bar cannot be proven
    # before the cutoff; every other gate means no value was collected.
    if reason == "session_calendar_unavailable":
        return "time_unproven"
    return "not_collected"


async def _add_sector_strength(
    db: AsyncSession,
    market: str,
    cutoff: datetime,
    values: dict[str, dict[str, Observation]],
) -> dict[str, Any]:
    from app.services.invest_sector_strength import sector_strength_at

    snapshot = await sector_strength_at(db, market, known_at=cutoff)
    applied: dict[str, str | None] = {}
    reasons: dict[str, UnusedReason] = {}
    event_at = snapshot.event_at
    if event_at is None:
        reasons = dict.fromkeys(
            values, _sector_unused_reason(snapshot.state, snapshot.reason)
        )
    elif cutoff - event_at > SECTOR_MAX_AGE:
        reasons = dict.fromkeys(values, "stale")
    else:
        for symbol, symbol_values in values.items():
            point = snapshot.points.get(symbol)
            if point is None:
                continue
            source = f"invest_sector_strength:{point.sector_key}"
            symbol_values["sector_strength"] = Observation(
                point.score, event_at, point.observed_at, source
            )
            applied[symbol] = source
    first = snapshot.first_stored_session
    return {
        "source": SECTOR_SOURCE,
        "source_state": "wired" if snapshot.state == "ready" else "unavailable",
        "first_stored_session": first,
        "first_stored_session_reason": None
        if first is not None
        else "no_stored_session",
        "covered_symbols": len(applied),
        "source_reason": snapshot.reason,
        "symbols": _symbol_states(sorted(values), applied, reasons),
    }


async def _add_rsi_5m(
    db: AsyncSession,
    cutoff: datetime,
    values: dict[str, dict[str, Observation]],
) -> dict[str, Any]:
    try:
        async with db.begin_nested():
            observations, reasons, first = await _read_rsi_5m(
                db, cutoff, sorted(values)
            )
    except ProgrammingError as exc:
        if not _undefined_table(exc):
            raise
        return {
            "source": RSI_5M_SOURCE,
            "source_state": "not_collected",
            "first_stored_session": None,
            "first_stored_session_reason": "source_not_collected",
            "covered_symbols": 0,
            "source_reason": "source_table_absent",
            "symbols": _symbol_states(sorted(values), {}, {}),
        }
    applied: dict[str, str | None] = {}
    for symbol, observation in observations.items():
        if symbol not in values:
            continue
        values[symbol]["rsi_5m"] = observation
        applied[symbol] = observation.source
    return {
        "source": RSI_5M_SOURCE,
        "source_state": "wired",
        "first_stored_session": first,
        "first_stored_session_reason": None
        if first is not None
        else "no_stored_session",
        "covered_symbols": len(applied),
        "source_reason": None if observations else "no_stored_session",
        "symbols": _symbol_states(sorted(values), applied, reasons),
    }


def event_direction_label(source: str | None) -> str | None:
    """Row label of an event_direction source: toss_ai, analyst_action, earnings_result."""
    if source is None:
        return None
    if source in EVENT_DIRECTION_LABELS:
        return EVENT_DIRECTION_LABELS[source]
    if source.endswith(":earnings"):
        return "earnings_result"
    return None


async def _add_event_direction(
    db: AsyncSession,
    market: str,
    cutoff: datetime,
    values: dict[str, dict[str, Observation]],
) -> dict[str, Any]:
    """Attach the event direction; a missing direction is ``not_collected``.

    An explicit neutral is a used value ``0``, never a missing one.
    """
    directions = await event_direction(db, sorted(values), market, cutoff)  # type: ignore[arg-type]
    applied: dict[str, str | None] = {}
    for symbol, item in directions.items():
        label = event_direction_label(item.source)
        if (
            symbol not in values
            or item.direction is None
            or item.observed_at is None
            or item.received_at is None
            or label is None
        ):
            continue
        values[symbol]["event_direction"] = Observation(
            Decimal(item.direction),
            item.observed_at,
            item.received_at,
            f"{item.source}:{item.event_ref}" if item.event_ref else item.source,
        )
        applied[symbol] = label
    return {
        "source": EVENT_DIRECTION_SOURCE,
        "source_state": "wired",
        "first_stored_session": None,
        # A composite of several stores: no single first stored session.
        "first_stored_session_reason": "not_tracked",
        "covered_symbols": len(applied),
        "source_reason": None,
        "symbols": _symbol_states(sorted(values), applied, {}),
    }


async def add_provisional_factors(
    db: AsyncSession,
    market: str,
    cutoff: datetime,
    values: dict[str, dict[str, Observation]],
) -> dict[str, dict[str, Any]]:
    """Attach the provisional factors to every candidate's observations.

    Returns per-factor source evidence for the stored run: which source,
    whether it answered, the first stored session of that source at the
    cutoff, and (under ``symbols``, not stored at run level) the per-symbol
    verdict -- the row's source label when used, else one ``UNUSED_REASONS``
    reason. A symbol without an admissible value simply gets no factor, which
    the ranking reports as missing -- never as zero.

    Evidence is emitted even when the candidate set is empty, so an empty run
    records ``wired`` with only its source's first stored session rather than
    falling back to a "no source" state.
    """
    sources: dict[str, dict[str, Any]] = {}
    if market in FACTOR_MARKETS["rsi_5m"]:
        sources["rsi_5m"] = await _add_rsi_5m(db, cutoff, values)
    if market in FACTOR_MARKETS["sector_strength"]:
        sources["sector_strength"] = await _add_sector_strength(
            db, market, cutoff, values
        )
    if market in FACTOR_MARKETS["event_direction"]:
        sources["event_direction"] = await _add_event_direction(
            db, market, cutoff, values
        )
    return sources
