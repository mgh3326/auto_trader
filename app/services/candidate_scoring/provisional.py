"""Provisional scoring factors (hk 7856): data read for judgment, not yet validated.

Two sources that were verification-only now feed the buy and sell scores at
half weight until hk 7858 validates them over 20 stored sessions:

- ``rsi_5m``: the latest closed 5-minute RSI(14) of the same KST session day
  from the hk 7790 store (``research.kr_rsi_5m``). KR only.
- ``sector_strength``: the symbol's industry strength from the hk 7325 view,
  computed from bars stored and settled strictly before the cutoff. A market
  that fails the coverage gate yields no value at all.

``toss_ai_direction`` (hk 7857) and ``intraday_investor_flow`` (hk 7826/7827)
are declared slots with no reader yet: they always report ``not_collected``
and never a zero.

Every read is point in time: the cutoff must be strictly after both the
observation instant and its storage instant. A provisional factor that is not
used carries exactly one closed reason (hk 7904): ``not_collected`` (nothing
usable is stored for this symbol/session, including a NULL store value),
``time_unproven`` (a row exists but its availability before the cutoff cannot
be proven -- not yet closed, or first received/stored at or after the cutoff),
``stale`` (the latest admissible value is older than the allowed age, e.g. a
closed KR session) or ``not_applicable`` (the market does not use the factor).
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import bindparam, text
from sqlalchemy.exc import DBAPIError, ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.candidate_scoring.ranking import Observation

KST = ZoneInfo("Asia/Seoul")
RSI_5M_SOURCE = "research.kr_rsi_5m"
SECTOR_SOURCE = "invest_sector_strength"
FACTOR_SOURCES: dict[str, str] = {
    "rsi_5m": RSI_5M_SOURCE,
    "sector_strength": SECTOR_SOURCE,
}
# Declared factor slots whose source tables do not exist yet.
PENDING_FACTORS: dict[str, str] = {
    "toss_ai_direction": "toss_ai_direction",
    "intraday_investor_flow": "intraday_investor_flow",
}
# Markets where a wired source can answer for a symbol.
FACTOR_MARKETS: dict[str, frozenset[str]] = {
    "rsi_5m": frozenset({"kr"}),
    "sector_strength": frozenset({"kr", "us"}),
}
# The closed vocabulary a run stores for a provisional factor that was not used.
UNUSED_REASONS = ("not_collected", "time_unproven", "stale", "not_applicable")
# rsi_5m only answers for the cutoff's own KST session day: an older session is
# beyond the allowed age. The classification read looks this far back so a
# symbol that is merely stale is not reported as never collected.
_RSI_LOOKBACK = timedelta(days=30)
# A sector score older than this many calendar days is reported stale and not
# used. It covers a normal weekend plus a holiday; beyond that the daily-bar
# collection is presumed interrupted.
SECTOR_MAX_AGE = timedelta(days=4)
_UNDEFINED_TABLE = "42P01"
# research_candles.rsi_5m buckets are five minutes wide; a bucket is only a
# usable observation once it has closed before the cutoff.
BUCKET_WIDTH = timedelta(minutes=5)

_RSI_5M = text("""
    SELECT symbol, venue, bucket_start, rsi, first_received_at, stored_at
    FROM research.kr_rsi_5m
    WHERE policy_version = :policy_version AND symbol IN :symbols
      AND bucket_start >= :floor
    ORDER BY symbol, bucket_start DESC, venue ASC
""").bindparams(bindparam("symbols", expanding=True))
_RSI_5M_FIRST = text("""
    SELECT min((bucket_start AT TIME ZONE 'Asia/Seoul')::date) AS session
    FROM research.kr_rsi_5m
    WHERE first_received_at < :cutoff AND stored_at < :cutoff
""")


@dataclass(frozen=True)
class ProvisionalInputs:
    """What the provisional readers attached and why the rest was skipped."""

    sources: dict[str, dict[str, Any]] = field(default_factory=dict)
    # factor -> symbol -> one of UNUSED_REASONS. A used factor has no entry.
    reasons: dict[str, dict[str, str]] = field(default_factory=dict)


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


def unused_reasons(market: str, symbols: Sequence[str]) -> dict[str, dict[str, str]]:
    """Baseline reasons: pending slots are uncollected, foreign markets N/A."""
    reasons: dict[str, dict[str, str]] = {
        name: dict.fromkeys(symbols, "not_collected") for name in PENDING_FACTORS
    }
    for name, markets in FACTOR_MARKETS.items():
        if market not in markets:
            reasons[name] = dict.fromkeys(symbols, "not_applicable")
    return reasons


def _undefined_table(exc: DBAPIError) -> bool:
    original = exc.orig
    return _UNDEFINED_TABLE in {
        getattr(original, "sqlstate", None),
        getattr(original, "pgcode", None),
    }


def _admissible(row: Any, cutoff: datetime, day: date) -> bool:
    start = row["bucket_start"]
    received = row["first_received_at"]
    stored = row["stored_at"]
    if start is None or received is None or stored is None:
        return False
    if start.astimezone(KST).date() != day:
        return False
    if start + BUCKET_WIDTH >= cutoff:
        return False
    if stored >= cutoff or received >= cutoff or received > stored:
        return False
    return received >= start


def rsi_5m_observations(
    rows: Sequence[Any], cutoff: datetime
) -> dict[str, Observation]:
    """Latest closed 5-minute RSI per symbol, or nothing for that symbol.

    Rows arrive newest first (``bucket_start DESC``). Only a bucket that has
    closed before the cutoff, whose RSI row was stored before it, and whose
    minutes were received before it can decide a symbol: an open bucket, or one
    written at/after the cutoff, falls through to the latest earlier admissible
    bucket. The first admissible row *decides* the symbol, so a NULL or invalid
    RSI there yields no observation instead of an older, milder bucket.

    ``stored_at`` is when the RSI observation itself was appended, which is
    what makes it knowable; ``first_received_at`` only covers the underlying
    minutes and can precede a late writer run.
    """
    day = cutoff.astimezone(KST).date()
    result: dict[str, Observation] = {}
    decided: set[str] = set()
    for row in rows:
        symbol = row["symbol"]
        if symbol in decided:
            continue
        if row["bucket_start"] is None or row["first_received_at"] is None:
            continue
        if row["stored_at"] is None:
            continue
        if row["bucket_start"].astimezone(KST).date() != day:
            continue
        if not _admissible(row, cutoff, day):
            continue
        decided.add(symbol)
        value = row["rsi"]
        if value is None:
            continue
        try:
            score = Decimal(str(value))
        except (InvalidOperation, ValueError):
            continue
        if not score.is_finite() or not 0 <= score <= 100:
            continue
        result[symbol] = Observation(
            score, row["bucket_start"], row["stored_at"], f"kr_rsi_5m:{row['venue']}"
        )
    return result


def rsi_5m_unused_reasons(rows: Sequence[Any], cutoff: datetime) -> dict[str, str]:
    """Closed reason per symbol the selector did not answer for.

    Every symbol in ``rows`` gets a reason unless it is used; symbols missing
    from ``rows`` are the caller's to classify (``not_collected``).
    """
    day = cutoff.astimezone(KST).date()
    used = rsi_5m_observations(rows, cutoff)
    by_symbol: dict[str, list[Any]] = {}
    for row in rows:
        by_symbol.setdefault(row["symbol"], []).append(row)
    reasons: dict[str, str] = {}
    for symbol, symbol_rows in by_symbol.items():
        if symbol in used:
            continue
        today = [row for row in symbol_rows if _on_day(row, day)]
        if not today:
            # No value for this session at all: stale if the source has an
            # older stored value, otherwise nothing was ever collected.
            older = [
                row
                for row in symbol_rows
                if row["stored_at"] is not None and row["stored_at"] < cutoff
            ]
            reasons[symbol] = "stale" if older else "not_collected"
            continue
        latest_closed = next(
            (row for row in today if _closed_window(row, cutoff)),
            None,
        )
        if latest_closed is None:
            # Every bucket of the session is still open at the cutoff.
            reasons[symbol] = "time_unproven"
            continue
        stored = latest_closed["stored_at"]
        received = latest_closed["first_received_at"]
        if (
            stored is None
            or received is None
            or stored >= cutoff
            or received >= cutoff
            or received > stored
            or received < latest_closed["bucket_start"]
        ):
            reasons[symbol] = "time_unproven"
            continue
        # The latest closed bucket decides: a NULL/unusable value is collected
        # but not a value, never a reason to fall back to an older bucket.
        reasons[symbol] = "not_collected"
    return reasons


def _on_day(row: Any, day: date) -> bool:
    start = row["bucket_start"]
    return start is not None and start.astimezone(KST).date() == day


def _closed_window(row: Any, cutoff: datetime) -> bool:
    start = row["bucket_start"]
    return start is not None and start + BUCKET_WIDTH < cutoff


async def _read_rsi_5m(
    db: AsyncSession, cutoff: datetime, symbols: Sequence[str]
) -> tuple[list[Any], date | None]:
    from app.services.research_candles.rsi_5m import POLICY_VERSION

    params = {
        "policy_version": POLICY_VERSION,
        "symbols": sorted(symbols),
        "floor": cutoff - _RSI_LOOKBACK,
    }
    rows = list((await db.execute(_RSI_5M, params)).mappings().all())
    first = (await db.execute(_RSI_5M_FIRST, {"cutoff": cutoff})).scalar()
    return rows, first


async def _add_rsi_5m(
    db: AsyncSession,
    cutoff: datetime,
    values: dict[str, dict[str, Observation]],
) -> tuple[dict[str, Any], dict[str, str]]:
    symbols = sorted(values)
    try:
        async with db.begin_nested():
            rows, first = await _read_rsi_5m(db, cutoff, symbols)
    except ProgrammingError as exc:
        if not _undefined_table(exc):
            raise
        return (
            {
                "source": RSI_5M_SOURCE,
                "source_state": "not_collected",
                "first_stored_session": None,
                "first_stored_session_reason": "source_not_collected",
                "covered_symbols": 0,
                "source_reason": "source_table_absent",
            },
            dict.fromkeys(symbols, "not_collected"),
        )
    observations = rsi_5m_observations(rows, cutoff)
    unused = rsi_5m_unused_reasons(rows, cutoff)
    applied = 0
    for symbol, observation in observations.items():
        if symbol not in values:
            continue
        values[symbol]["rsi_5m"] = observation
        applied += 1
    reasons = dict.fromkeys(symbols, "not_collected")
    reasons.update(unused)
    reasons = {
        symbol: reason
        for symbol, reason in reasons.items()
        if symbol not in observations
    }
    return (
        {
            "source": RSI_5M_SOURCE,
            "source_state": "wired",
            "first_stored_session": first,
            "first_stored_session_reason": None
            if first is not None
            else "no_stored_session",
            "covered_symbols": applied,
            "source_reason": None if observations else "no_stored_session",
        },
        reasons,
    )


async def _add_sector_strength(
    db: AsyncSession,
    market: str,
    cutoff: datetime,
    values: dict[str, dict[str, Observation]],
) -> tuple[dict[str, Any], dict[str, str]]:
    from app.services.invest_sector_strength import sector_strength_at

    snapshot = await sector_strength_at(db, market, known_at=cutoff)
    symbols = sorted(values)
    if snapshot.state != "ready" or snapshot.event_at is None:
        reason = (
            "time_unproven"
            if snapshot.reason == "session_calendar_unavailable"
            else "not_collected"
        )
        return (
            {
                "source": SECTOR_SOURCE,
                "source_state": "unavailable",
                "first_stored_session": snapshot.first_stored_session,
                "first_stored_session_reason": "no_stored_session"
                if snapshot.first_stored_session is None
                else None,
                "covered_symbols": 0,
                "source_reason": snapshot.reason,
            },
            dict.fromkeys(symbols, reason),
        )
    event_at = snapshot.event_at
    stale = cutoff - event_at > SECTOR_MAX_AGE
    applied = 0
    reasons: dict[str, str] = {}
    for symbol in symbols:
        point = snapshot.points.get(symbol)
        if point is None:
            reasons[symbol] = "not_collected"
        elif stale:
            reasons[symbol] = "stale"
        else:
            values[symbol]["sector_strength"] = Observation(
                point.score,
                event_at,
                point.observed_at,
                f"invest_sector_strength:{point.sector_key}",
            )
            applied += 1
    first = snapshot.first_stored_session
    return (
        {
            "source": SECTOR_SOURCE,
            "source_state": "wired",
            "first_stored_session": first,
            "first_stored_session_reason": None
            if first is not None
            else "no_stored_session",
            "covered_symbols": applied,
            "source_reason": None if applied else "no_usable_value",
        },
        reasons,
    )


async def add_provisional_factors(
    db: AsyncSession,
    market: str,
    cutoff: datetime,
    values: dict[str, dict[str, Observation]],
) -> ProvisionalInputs:
    """Attach the provisional factors and record why the rest were skipped.

    Returns per-factor source evidence for the stored run (which source,
    whether it answered, the first stored session of that source at the cutoff)
    and, per factor, the closed reason for every symbol it did not answer for.
    A symbol without an admissible value simply gets no factor, which the
    ranking reports with that reason -- never as zero.
    """
    symbols = sorted(values)
    reasons = unused_reasons(market, symbols)
    sources: dict[str, dict[str, Any]] = {}
    if market in FACTOR_MARKETS["rsi_5m"]:
        sources["rsi_5m"], reasons["rsi_5m"] = await _add_rsi_5m(db, cutoff, values)
    if market in FACTOR_MARKETS["sector_strength"]:
        (
            sources["sector_strength"],
            reasons["sector_strength"],
        ) = await _add_sector_strength(db, market, cutoff, values)
    return ProvisionalInputs(sources, reasons)
