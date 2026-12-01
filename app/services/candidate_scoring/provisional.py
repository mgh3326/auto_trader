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
observation instant and its storage instant.
"""

from collections.abc import Sequence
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
_UNDEFINED_TABLE = "42P01"
# research_candles.rsi_5m buckets are five minutes wide; a bucket is only a
# usable observation once it has closed before the cutoff.
BUCKET_WIDTH = timedelta(minutes=5)

_RSI_5M = text("""
    SELECT DISTINCT ON (symbol) symbol, venue, bucket_start, rsi,
           first_received_at, stored_at
    FROM research.kr_rsi_5m
    WHERE policy_version = :policy_version AND symbol IN :symbols
      AND (bucket_start AT TIME ZONE 'Asia/Seoul')::date = :day
      AND bucket_start + interval '5 minutes' < :cutoff
      AND first_received_at < :cutoff
      AND stored_at < :cutoff
    ORDER BY symbol, bucket_start DESC, venue ASC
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
        start = row["bucket_start"]
        received = row["first_received_at"]
        stored = row["stored_at"]
        if start is None or received is None or stored is None:
            continue
        if start.astimezone(KST).date() != day:
            continue
        if start + BUCKET_WIDTH >= cutoff:
            continue
        # The row must have existed at the cutoff, and its inputs must have
        # been received no later than the row was written.
        if stored >= cutoff or received >= cutoff or received > stored:
            continue
        if received < start:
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
            score, start, stored, f"kr_rsi_5m:{row['venue']}"
        )
    return result


async def _read_rsi_5m(
    db: AsyncSession, cutoff: datetime, symbols: Sequence[str]
) -> tuple[dict[str, Observation], date | None]:
    from app.services.research_candles.rsi_5m import POLICY_VERSION

    params = {
        "policy_version": POLICY_VERSION,
        "symbols": sorted(symbols),
        "day": cutoff.astimezone(KST).date(),
        "cutoff": cutoff,
    }
    rows = (await db.execute(_RSI_5M, params)).mappings().all()
    first = (await db.execute(_RSI_5M_FIRST, {"cutoff": cutoff})).scalar()
    return rsi_5m_observations(rows, cutoff), first


async def _add_sector_strength(
    db: AsyncSession,
    market: str,
    cutoff: datetime,
    values: dict[str, dict[str, Observation]],
) -> dict[str, Any]:
    from app.services.invest_sector_strength import sector_strength_at

    snapshot = await sector_strength_at(db, market, known_at=cutoff)
    applied = 0
    event_at = snapshot.event_at
    if event_at is not None:
        for symbol, symbol_values in values.items():
            point = snapshot.points.get(symbol)
            if point is None:
                continue
            symbol_values["sector_strength"] = Observation(
                point.score,
                event_at,
                point.observed_at,
                f"invest_sector_strength:{point.sector_key}",
            )
            applied += 1
    first = snapshot.first_stored_session
    return {
        "source": SECTOR_SOURCE,
        "source_state": "wired" if snapshot.state == "ready" else "unavailable",
        "first_stored_session": first,
        "first_stored_session_reason": None
        if first is not None
        else "no_stored_session",
        "covered_symbols": applied,
        "source_reason": snapshot.reason,
    }


async def _add_rsi_5m(
    db: AsyncSession,
    cutoff: datetime,
    values: dict[str, dict[str, Observation]],
) -> dict[str, Any]:
    try:
        async with db.begin_nested():
            observations, first = await _read_rsi_5m(db, cutoff, sorted(values))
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
        }
    applied = 0
    for symbol, observation in observations.items():
        if symbol not in values:
            continue
        values[symbol]["rsi_5m"] = observation
        applied += 1
    return {
        "source": RSI_5M_SOURCE,
        "source_state": "wired",
        "first_stored_session": first,
        "first_stored_session_reason": None
        if first is not None
        else "no_stored_session",
        "covered_symbols": applied,
        "source_reason": None if observations else "no_stored_session",
    }


async def add_provisional_factors(
    db: AsyncSession,
    market: str,
    cutoff: datetime,
    values: dict[str, dict[str, Observation]],
) -> dict[str, dict[str, Any]]:
    """Attach the provisional factors to every candidate's observations.

    Returns per-factor source evidence for the stored run: which source,
    whether it answered, and the first stored session of that source at the
    cutoff. A symbol without an admissible value simply gets no factor, which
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
    return sources
