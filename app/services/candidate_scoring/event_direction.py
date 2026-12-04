"""hk 7859: point-in-time event direction input for candidate scoring.

Read-only. The operator direction (2026-12-01,
``decision/2026-12-01/at-provisional-inputs-for-trading``) is to fill the same
"why it moved + direction" input that the Toss AI signal carries from our own
sources, and to use it as a provisional scoring input. The Toss AI signal is
read from the m1 aside session only and covers holdings/favourites; the other
sources cover a symbol even when Toss has no signal.

Direction vocabulary: ``1`` up, ``-1`` down, ``0`` explicit neutral (the
provider recorded a rating/target/result that states no change), and ``None``
for missing (no usable record at the cutoff). Missing is never coerced to
neutral.

Priority, first match wins:

1. ``toss_ai`` — the hk 7857 Toss AI signal store, ``signalDirection`` for the
   cutoff's KST session day. The store lands with hk 7857; until its relation
   exists (or if its provisional shape differs) this source is skipped and the
   next source answers.
2. ``benzinga:analyst_rating`` / ``naver_research:goal_price`` — US: Benzinga ``analyst_rating`` rows (rating action and
   price target current vs prior); KR: ``research_reports`` Naver goal price vs
   the same broker's previous goal price for the symbol. Last 3 sessions.
3. ``benzinga:analyst_insight`` — US, only for symbols the step above left
   missing: the newest in-window Benzinga ``analyst_insight`` row, mapped by the
   closed ``action`` / ``rating`` table of ``insight_direction`` (the calendar
   above covers ~29 large caps; insights cover every US symbol). Last 3
   sessions. Insight narrative text is never read.
4. ``<source>:earnings`` — US: ``eps``/``revenue`` actual vs estimate of a
   released earnings event, within 2 sessions after the release.
5. Otherwise missing.

Point-in-time, in the shape of ``non_price.py``: the provider time and our own
first receipt must both fall before the cutoff, and the row (and its value row)
must not have been written or revised at or after it. Date-only provider times
are a lower bound at the local day start; the receipt is what proves the value
was available. Direction is never inferred from headline keywords — LLM
judgement stays out of process (hard rule 1).
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import bindparam, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.candidate_scoring.policy import Market
from app.services.collection_usage import record_collection_reader_hits
from app.services.market_events.session_calendar import (
    next_trading_session,
    previous_trading_session,
)
from app.services.us_premarket_forward.rules import benzinga_release_instant

SOURCE_TOSS_AI = "toss_ai"
SOURCE_BENZINGA_ANALYST = "benzinga:analyst_rating"
SOURCE_NAVER_ANALYST = "naver_research:goal_price"
SOURCE_BENZINGA_INSIGHT = "benzinga:analyst_insight"

# The hk 7857 store's relation. Its column contract (symbol, base_date DATE,
# signal_direction, observed_at, first_received_at, ingested_at) is pinned by
# tests/services/toss_ai_signals/test_migration_shape.py. The read stays
# provisional: a missing relation (or a shape that does not match these
# columns) is treated as "no Toss signal", never as an error.
TOSS_AI_SIGNALS_TABLE = "public.toss_ai_signals"

ANALYST_WINDOW_SESSIONS = 3
EARNINGS_WINDOW_SESSIONS = 2
# Provider rows considered before the per-session windows are applied.
_LOOKBACK_DAYS = 10
# Previous Naver goal prices may sit further back than the current report.
_KR_PREVIOUS_LOOKBACK_DAYS = 120

_LOCAL_ZONE: Mapping[str, ZoneInfo] = {
    "kr": ZoneInfo("Asia/Seoul"),
    "us": ZoneInfo("America/New_York"),
}

_TOSS_UP = frozenset({"BUY", "STRONG_BUY", "UP", "POSITIVE"})
_TOSS_DOWN = frozenset({"SELL", "STRONG_SELL", "DOWN", "NEGATIVE"})
_TOSS_NEUTRAL = frozenset({"NEUTRAL", "HOLD", "NONE", "FLAT"})


@dataclass(frozen=True)
class EventDirection:
    """One symbol's event direction as it was provable at the cutoff."""

    direction: int | None
    source: str | None
    event_ref: str | None
    observed_at: datetime | None
    received_at: datetime | None

    @property
    def missing(self) -> bool:
        return self.direction is None


MISSING = EventDirection(None, None, None, None, None)


# ---- pure classification ---------------------------------------------------


def toss_direction(value: object) -> int | None:
    """Closed mapping of a Toss ``signalDirection``, ``None`` if unknown.

    The real payload encodes direction as integer ``1``/``-1`` (stored as the
    text ``"1"``/``"-1"``); ``0`` and other numbers are missing. Text tokens
    (``BUY``, ``NEUTRAL``...) keep their existing mapping.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value in (1, -1) else None
    if not isinstance(value, str):
        return None
    token = value.strip().upper().replace(" ", "_")
    if token in ("1", "+1"):
        return 1
    if token == "-1":
        return -1
    if token in _TOSS_UP:
        return 1
    if token in _TOSS_DOWN:
        return -1
    if token in _TOSS_NEUTRAL:
        return 0
    return None


def _has_any(value: object, tokens: Sequence[str]) -> bool:
    if not isinstance(value, str):
        return False
    lowered = value.strip().lower()
    return any(token in lowered for token in tokens)


_UPGRADE = ("upgrad",)
_DOWNGRADE = ("downgrad",)
_RAISE = ("rais", "lift", "boost", "hike")
_CUT = ("lower", "cut", "reduc", "slash")


def analyst_direction(
    *,
    rating_prior: object,
    rating_current: object,
    pt_prior: object,
    pt_current: object,
    action_company: object,
    action_pt: object,
) -> int | None:
    """Direction of one analyst action row, ``None`` when it states nothing.

    A downgrade or price-target cut wins over an opposite upgrade or raise (the
    conservative reading of a mixed row). A row that carries rating or target
    evidence without a directional one is explicit neutral (``0``); a row with
    no usable evidence at all is missing (``None``).
    """
    prior = _decimal(pt_prior)
    current = _decimal(pt_current)
    target_down = prior is not None and current is not None and current < prior
    target_up = prior is not None and current is not None and current > prior
    down = (
        _has_any(action_company, _DOWNGRADE) or _has_any(action_pt, _CUT) or target_down
    )
    up = _has_any(action_company, _UPGRADE) or _has_any(action_pt, _RAISE) or target_up
    if down:
        return -1
    if up:
        return 1
    evidence = (
        rating_prior,
        rating_current,
        prior,
        current,
        action_company,
        action_pt,
    )
    if any(value not in (None, "") for value in evidence):
        return 0
    return None


_INSIGHT_BY_RATING_ACTIONS = frozenset({"assumes", "resumes", "reinstates"})
_INSIGHT_NEUTRAL_ACTIONS = frozenset({"maintains", "reiterates"})
_INSIGHT_RATING_UP = frozenset(
    {
        "buy",
        "strong buy",
        "overweight",
        "outperform",
        "market outperform",
        "sector outperform",
        "accumulate",
        "positive",
        "top pick",
        "conviction buy",
    }
)
_INSIGHT_RATING_DOWN = frozenset(
    {
        "sell",
        "strong sell",
        "underweight",
        "underperform",
        "market underperform",
        "sector underperform",
        "reduce",
        "negative",
    }
)
_INSIGHT_RATING_NEUTRAL = frozenset(
    {
        "hold",
        "neutral",
        "equal-weight",
        "equal weight",
        "market perform",
        "sector perform",
        "sector weight",
        "peer perform",
        "in-line",
        "perform",
        "market weight",
    }
)


def _insight_rating_direction(rating: object) -> int | None:
    if not isinstance(rating, str):
        return None
    token = rating.strip().lower()
    if token in _INSIGHT_RATING_UP:
        return 1
    if token in _INSIGHT_RATING_DOWN:
        return -1
    if token in _INSIGHT_RATING_NEUTRAL:
        return 0
    return None


def insight_direction(action: object, rating: object) -> int | None:
    """Direction of one Benzinga ``analyst_insight`` row, ``None`` unanswered.

    Closed tables over the provider's ``action`` and ``rating`` strings
    (case-insensitive, trimmed). An upgrade / downgrade states its own
    direction; ``maintains`` / ``reiterates`` is explicit neutral; initiations
    and (re)assumptions take the direction of the rating. Anything outside the
    tables — including an empty action — does not answer. The insight narrative
    is never read (hard rule 1).
    """
    if not isinstance(action, str):
        return None
    token = action.strip().lower()
    if token.startswith("upgrade"):
        return 1
    if token.startswith("downgrade"):
        return -1
    if token in _INSIGHT_NEUTRAL_ACTIONS:
        return 0
    if token.startswith("initiate") or token in _INSIGHT_BY_RATING_ACTIONS:
        return _insight_rating_direction(rating)
    return None


def target_price_direction(prior: object, current: object) -> int | None:
    """KR goal price current vs the same broker's previous, ``None`` unanswered."""
    before = _decimal(prior)
    after = _decimal(current)
    if before is None or after is None:
        return None
    if after > before:
        return 1
    if after < before:
        return -1
    return 0


def earnings_direction(actual: object, estimate: object) -> int | None:
    """Reported result vs the estimate, ``None`` when either side is absent."""
    reported = _decimal(actual)
    expected = _decimal(estimate)
    if reported is None or expected is None:
        return None
    if reported > expected:
        return 1
    if reported < expected:
        return -1
    return 0


# ---- small conversions -----------------------------------------------------


def _decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def _aware(value: Any) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    return value if value.utcoffset() is not None else value.replace(tzinfo=UTC)


def _day_start(day: date, zone: ZoneInfo) -> datetime:
    return datetime.combine(day, datetime.min.time(), tzinfo=zone).astimezone(UTC)


def _event_ref(event_uuid: Any) -> str | None:
    """``MarketEvent.event_ref`` (``evt-`` + sha256(uuid bytes)[:20])."""
    if isinstance(event_uuid, UUID):
        return "evt-" + hashlib.sha256(event_uuid.bytes).hexdigest()[:20]
    return None


def _digest_ref(kind: str, key: str) -> str:
    return f"{kind}-" + hashlib.sha256(key.encode()).hexdigest()[:20]


_PROVISIONAL_SHAPE_SQLSTATES = frozenset({"42P01", "42703", "42501"})


def _provisional_shape_error(exc: ProgrammingError) -> bool:
    """A missing relation/column/grant for the provisional Toss store."""
    orig = getattr(exc, "orig", None)
    sqlstate = getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)
    return sqlstate in _PROVISIONAL_SHAPE_SQLSTATES


def _missibility(
    *,
    observed_at: datetime | None,
    received_at: datetime | None,
    cutoff: datetime,
) -> bool:
    """Provider time and first receipt both strictly before the cutoff."""
    if received_at is None or received_at >= cutoff:
        return False
    if observed_at is not None and observed_at >= cutoff:
        return False
    return True


def within_last_sessions(
    market: Market, day: date, event_day: date, sessions: int
) -> bool:
    """``event_day`` is one of the last ``sessions`` sessions up to ``day``.

    ``day`` itself counts as the first session when it is a session, so
    ``sessions=3`` at a 2026-11-30 US cutoff admits 11-30, 11-27 and 11-25 and
    rejects 11-24.
    """
    if event_day > day:
        return False
    floor = day
    for _ in range(max(sessions - 1, 0)):
        floor = previous_trading_session(market, floor)  # type: ignore[arg-type]
        if floor is None:
            return False
    return event_day >= floor


def within_sessions_after(
    market: Market, day: date, event_day: date, sessions: int
) -> bool:
    """``day`` is at most ``sessions`` sessions after ``event_day``."""
    if event_day > day:
        return False
    horizon = event_day
    for _ in range(sessions):
        horizon = next_trading_session(market, horizon)  # type: ignore[arg-type]
        if horizon is None:
            return False
    return day <= horizon


# ---- reads -----------------------------------------------------------------


async def _fetch(
    db: AsyncSession,
    query: str,
    params: dict[str, Any],
    *,
    expanding: bool = True,
) -> list[Any]:
    statement = text(query)
    if expanding:
        statement = statement.bindparams(bindparam("symbols", expanding=True))
    return list((await db.execute(statement, params)).mappings().all())


async def _has_relation(db: AsyncSession, name: str) -> bool:
    row = (
        await db.execute(
            text("SELECT to_regclass(:name) IS NOT NULL AS present"),
            {"name": name},
        )
    ).first()
    return bool(row and row[0])


_TOSS_AI = f"""
    SELECT DISTINCT ON (symbol)
           symbol, base_date, signal_direction, observed_at, first_received_at,
           coalesce(observed_at < :cutoff AND first_received_at < :cutoff
                    AND ingested_at < :cutoff, false) AS before_cutoff
    FROM {TOSS_AI_SIGNALS_TABLE}
    WHERE symbol IN :symbols AND base_date = :day
    ORDER BY symbol, before_cutoff DESC, observed_at DESC, first_received_at DESC
"""

_US_ANALYST = """
    SELECT e.id, e.event_uuid, e.symbol, e.event_date, e.published_at,
           e.provider_created_at, e.first_received_at, e.created_at, e.updated_at,
           e.revised_at, e.raw_payload_json,
           v.actual AS pt_actual, v.previous AS pt_previous,
           v.created_at AS value_created_at, v.updated_at AS value_updated_at
    FROM public.market_events e
    LEFT JOIN public.market_event_values v
      ON v.event_id = e.id AND v.metric_name = 'price_target'
    WHERE e.market = 'us' AND e.category = 'analyst_rating'
      AND e.source = 'benzinga' AND e.symbol IN :symbols
      AND e.event_date BETWEEN :floor_day AND :day
      AND e.first_received_at IS NOT NULL AND e.first_received_at < :cutoff
      AND e.created_at < :cutoff AND e.updated_at < :cutoff
      AND (e.revised_at IS NULL OR e.revised_at < :cutoff)
    ORDER BY e.symbol, e.event_date DESC, e.first_received_at DESC, e.id DESC
"""

_US_INSIGHT = """
    SELECT e.id, e.event_uuid, e.symbol, e.event_date,
           e.provider_updated_at, e.provider_created_at, e.first_received_at,
           e.created_at, e.updated_at, e.revised_at, e.raw_payload_json,
           va.value_details->>'value' AS action_value,
           va.created_at AS action_created_at, va.updated_at AS action_updated_at,
           vr.value_details->>'value' AS rating_value,
           vr.created_at AS rating_created_at, vr.updated_at AS rating_updated_at
    FROM public.market_events e
    LEFT JOIN public.market_event_values va
      ON va.event_id = e.id AND va.metric_name = 'action'
    LEFT JOIN public.market_event_values vr
      ON vr.event_id = e.id AND vr.metric_name = 'rating'
    WHERE e.market = 'us' AND e.category = 'analyst_insight'
      AND e.source = 'benzinga' AND e.symbol IN :symbols
      AND e.event_date BETWEEN :floor_day AND :day
      AND e.first_received_at IS NOT NULL AND e.first_received_at < :cutoff
      AND e.created_at < :cutoff AND e.updated_at < :cutoff
      AND (e.revised_at IS NULL OR e.revised_at < :cutoff)
    ORDER BY e.symbol, e.event_date DESC, e.first_received_at DESC, e.id DESC
"""

_KR_ANALYST = """
    SELECT r.id, r.dedup_key, r.analyst, r.published_date, r.published_at,
           r.first_received_at, r.created_at, r.updated_at, r.revised_at,
           r.symbol_candidates
    FROM public.research_reports r
    WHERE r.source = 'naver_research'
      AND r.published_date BETWEEN :floor_day AND :day
      AND r.first_received_at < :cutoff AND r.created_at < :cutoff
      AND r.updated_at < :cutoff
      AND (r.revised_at IS NULL OR r.revised_at < :cutoff)
      AND EXISTS (
          SELECT 1
          FROM jsonb_array_elements(
                   CASE WHEN jsonb_typeof(r.symbol_candidates) = 'array'
                        THEN r.symbol_candidates ELSE '[]'::jsonb END) AS candidate
          WHERE candidate->>'symbol' = ANY(CAST(:symbol_array AS text[]))
      )
    ORDER BY r.published_date DESC, r.first_received_at DESC, r.id DESC
"""

_US_EARNINGS = """
    SELECT e.id, e.event_uuid, e.symbol, e.event_date, e.source, e.status,
           e.published_at, e.provider_created_at, e.first_received_at,
           e.created_at, e.updated_at, e.revised_at,
           e.raw_payload_json->>'time' AS release_clock,
           v.id AS value_id, v.metric_name, v.actual, v.forecast,
           v.created_at AS value_created_at, v.updated_at AS value_updated_at
    FROM public.market_events e
    JOIN public.market_event_values v ON v.event_id = e.id
    WHERE e.market = 'us' AND e.category = 'earnings' AND e.status = 'released'
      AND e.symbol IN :symbols
      AND e.event_date BETWEEN :floor_day AND :day
      AND e.first_received_at IS NOT NULL AND e.first_received_at < :cutoff
      AND e.created_at < :cutoff AND e.updated_at < :cutoff
      AND (e.revised_at IS NULL OR e.revised_at < :cutoff)
      AND v.metric_name IN ('eps', 'revenue')
      AND v.created_at < :cutoff AND v.updated_at < :cutoff
    ORDER BY e.symbol, e.event_date DESC, e.first_received_at DESC, e.id DESC,
             (v.metric_name <> 'eps'), v.id
"""


async def _toss_rows(db: AsyncSession, params: dict[str, Any]) -> list[Any] | None:
    """Probe and read the provisional hk 7857 store inside a savepoint.

    The probe starts the caller's transaction, so a failing statement aborts it
    unless the whole attempt sits in its own savepoint. ``None`` means the
    relation does not exist yet.
    """
    async with db.begin_nested():
        if not await _has_relation(db, TOSS_AI_SIGNALS_TABLE):
            return None
        return await _fetch(db, _TOSS_AI, params)


async def _apply_toss(
    db: AsyncSession,
    symbols: Sequence[str],
    result: dict[str, EventDirection],
    cutoff: datetime,
    day: date,
    counts: dict[str, int] | None,
) -> None:
    try:
        rows = await _toss_rows(
            db, {"symbols": list(symbols), "day": day, "cutoff": cutoff}
        )
    except ProgrammingError as exc:
        # The hk 7857 store is provisional here: a missing relation, missing
        # column or missing grant degrades to "missing". Any other programming
        # error is a real bug and is not hidden. The savepoint above has
        # already rolled the failed attempt back, so the caller's transaction
        # stays usable.
        if not _provisional_shape_error(exc):
            raise
        return
    if rows is None:
        return
    if rows:
        await record_collection_reader_hits("toss_ai_signals", kind="strategy")
    if counts is not None:
        counts["loaded"] = len(rows)
        counts["usable_before_cutoff"] = 0
    for row in rows:
        if not row["before_cutoff"]:
            continue
        direction = toss_direction(row["signal_direction"])
        if direction is None or not result[row["symbol"]].missing:
            continue
        observed_at = _aware(row["observed_at"]) or _aware(row["first_received_at"])
        received_at = _aware(row["first_received_at"])
        if not _missibility(
            observed_at=observed_at, received_at=received_at, cutoff=cutoff
        ):
            continue
        if counts is not None:
            counts["usable_before_cutoff"] += 1
        result[row["symbol"]] = EventDirection(
            direction,
            SOURCE_TOSS_AI,
            f"toss-ai:{row['base_date'].isoformat()}:{row['symbol']}",
            observed_at,
            received_at,
        )


async def _apply_us_analyst(
    db: AsyncSession,
    symbols: Sequence[str],
    result: dict[str, EventDirection],
    cutoff: datetime,
    day: date,
) -> None:
    pending = [symbol for symbol in symbols if result[symbol].missing]
    if not pending:
        return
    rows = await _fetch(
        db,
        _US_ANALYST,
        {
            "symbols": pending,
            "day": day,
            "floor_day": day - timedelta(days=_LOOKBACK_DAYS),
            "cutoff": cutoff,
        },
    )
    if rows:
        await record_collection_reader_hits(
            "market_events:benzinga_calendars", kind="strategy"
        )
    for row in rows:
        symbol = row["symbol"]
        if not result[symbol].missing:
            continue
        if not within_last_sessions(
            "us", day, row["event_date"], ANALYST_WINDOW_SESSIONS
        ):
            continue
        payload = row["raw_payload_json"]
        payload = payload if isinstance(payload, Mapping) else {}
        received_at = _aware(row["first_received_at"])
        # Benzinga calendar rows carry no ``published_at``; the provider clock
        # is the row's ``time`` in America/New_York (hk 7300 mapping).
        published = (
            _aware(row["published_at"])
            or benzinga_release_instant(row["event_date"], payload.get("time"))
            or _aware(row["provider_created_at"])
        )
        observed_at = published or received_at
        if not _missibility(
            observed_at=observed_at, received_at=received_at, cutoff=cutoff
        ):
            continue
        value_current = value_prior = None
        if row["pt_actual"] is not None and row["pt_previous"] is not None:
            value_created = _aware(row["value_created_at"])
            value_updated = _aware(row["value_updated_at"])
            if (
                value_created is not None
                and value_updated is not None
                and value_created < cutoff
                and value_updated < cutoff
            ):
                value_current = row["pt_actual"]
                value_prior = row["pt_previous"]
        direction = analyst_direction(
            rating_prior=payload.get("rating_prior"),
            rating_current=payload.get("rating_current"),
            pt_prior=value_prior,
            pt_current=value_current,
            action_company=payload.get("action_company"),
            action_pt=payload.get("action_pt"),
        )
        if direction is None:
            continue
        result[symbol] = EventDirection(
            direction,
            SOURCE_BENZINGA_ANALYST,
            _event_ref(row["event_uuid"]) or _digest_ref("me", str(row["id"])),
            observed_at,
            received_at,
        )


def _insight_field(
    row: Any, name: str, payload: Mapping[str, Any], cutoff: datetime
) -> object:
    """A stored value row when it was written before the cutoff, else raw."""
    value = row[f"{name}_value"]
    created = _aware(row[f"{name}_created_at"])
    updated = _aware(row[f"{name}_updated_at"])
    if (
        value is not None
        and created is not None
        and updated is not None
        and created < cutoff
        and updated < cutoff
    ):
        return value
    return payload.get(name)


def _insight_provider_time(row: Any, payload: Mapping[str, Any]) -> datetime | None:
    stamped = _aware(row["provider_updated_at"]) or _aware(row["provider_created_at"])
    if stamped is not None:
        return stamped
    raw = payload.get("updated")
    if isinstance(raw, bool) or not isinstance(raw, int | float | str):
        return None
    try:
        return datetime.fromtimestamp(float(raw), tz=UTC)
    except (ValueError, OverflowError, OSError):
        return None


async def _apply_us_insight(
    db: AsyncSession,
    symbols: Sequence[str],
    result: dict[str, EventDirection],
    cutoff: datetime,
    day: date,
) -> None:
    pending = [symbol for symbol in symbols if result[symbol].missing]
    if not pending:
        return
    rows = await _fetch(
        db,
        _US_INSIGHT,
        {
            "symbols": pending,
            "day": day,
            "floor_day": day - timedelta(days=_LOOKBACK_DAYS),
            "cutoff": cutoff,
        },
    )
    for row in rows:
        symbol = row["symbol"]
        if not result[symbol].missing:
            continue
        if not within_last_sessions(
            "us", day, row["event_date"], ANALYST_WINDOW_SESSIONS
        ):
            continue
        payload = row["raw_payload_json"]
        payload = payload if isinstance(payload, Mapping) else {}
        received_at = _aware(row["first_received_at"])
        provider_time = _insight_provider_time(row, payload)
        observed_at = provider_time or received_at
        if not _missibility(
            observed_at=observed_at, received_at=received_at, cutoff=cutoff
        ):
            continue
        direction = insight_direction(
            _insight_field(row, "action", payload, cutoff),
            _insight_field(row, "rating", payload, cutoff),
        )
        if direction is None:
            continue
        result[symbol] = EventDirection(
            direction,
            SOURCE_BENZINGA_INSIGHT,
            _event_ref(row["event_uuid"]) or _digest_ref("me", str(row["id"])),
            observed_at,
            received_at,
        )


def _kr_candidates(row: Any, symbol: str) -> dict[str, Any] | None:
    candidates = row["symbol_candidates"]
    if not isinstance(candidates, list):
        return None
    for candidate in candidates:
        if isinstance(candidate, Mapping) and candidate.get("symbol") == symbol:
            return dict(candidate)
    return None


async def _apply_kr_analyst(
    db: AsyncSession,
    symbols: Sequence[str],
    result: dict[str, EventDirection],
    cutoff: datetime,
    day: date,
    zone: ZoneInfo,
) -> None:
    pending = [symbol for symbol in symbols if result[symbol].missing]
    if not pending:
        return
    rows = await _fetch(
        db,
        _KR_ANALYST,
        {
            "symbol_array": pending,
            "day": day,
            "floor_day": day - timedelta(days=_KR_PREVIOUS_LOOKBACK_DAYS),
            "cutoff": cutoff,
        },
        expanding=False,
    )
    # Rows arrive newest first. Per (symbol, broker): the newest report is the
    # current goal price and the one before it is the previous goal price.
    reports: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in rows:
        reported_at = _aware(row["published_at"])
        received_at = _aware(row["first_received_at"]) or _aware(row["created_at"])
        if not _missibility(
            observed_at=reported_at, received_at=received_at, cutoff=cutoff
        ):
            continue
        for symbol in pending:
            candidate = _kr_candidates(row, symbol)
            if candidate is None:
                continue
            broker = str(candidate.get("broker_code") or row["analyst"] or "").strip()
            if not broker:
                # Without a broker identity the "same broker" comparison cannot
                # be proven; the report is not an answer.
                continue
            reports.setdefault((symbol, broker), []).append(
                {
                    "goal_price": candidate.get("goal_price"),
                    "day": row["published_date"],
                    "observed_at": reported_at
                    or _day_start(row["published_date"], zone),
                    "received_at": received_at,
                    "ref": _digest_ref(
                        "rr", row["dedup_key"] or f"research_reports:{row['id']}"
                    ),
                }
            )
    answers: dict[str, EventDirection] = {}
    for (symbol, _broker), entries in reports.items():
        if len(entries) < 2:
            continue
        current, previous = entries[0], entries[1]
        if not within_last_sessions("kr", day, current["day"], ANALYST_WINDOW_SESSIONS):
            continue
        direction = target_price_direction(
            previous["goal_price"], current["goal_price"]
        )
        if direction is None:
            continue
        answer = EventDirection(
            direction,
            SOURCE_NAVER_ANALYST,
            current["ref"],
            current["observed_at"],
            current["received_at"],
        )
        best = answers.get(symbol)
        if best is None or (
            answer.observed_at,
            answer.event_ref,
        ) > (best.observed_at, best.event_ref):
            answers[symbol] = answer
    result.update(answers)


async def _apply_earnings(
    db: AsyncSession,
    symbols: Sequence[str],
    result: dict[str, EventDirection],
    cutoff: datetime,
    day: date,
) -> None:
    pending = [symbol for symbol in symbols if result[symbol].missing]
    if not pending:
        return
    rows = await _fetch(
        db,
        _US_EARNINGS,
        {
            "symbols": pending,
            "day": day,
            "floor_day": day - timedelta(days=_LOOKBACK_DAYS),
            "cutoff": cutoff,
        },
    )
    sources = {
        f"market_events:{row['source']}"
        for row in rows
        if row["source"] in {"benzinga", "finnhub", "wisefn"}
    }
    await record_collection_reader_hits(*sorted(sources), kind="strategy")
    for row in rows:
        symbol = row["symbol"]
        if not result[symbol].missing:
            continue
        if not within_sessions_after(
            "us", day, row["event_date"], EARNINGS_WINDOW_SESSIONS
        ):
            continue
        received_at = _aware(row["first_received_at"])
        published = _aware(row["published_at"]) or _aware(row["provider_created_at"])
        if row["source"] == "benzinga":
            published = published or benzinga_release_instant(
                row["event_date"], row["release_clock"]
            )
        observed_at = published or received_at
        if not _missibility(
            observed_at=observed_at, received_at=received_at, cutoff=cutoff
        ):
            continue
        direction = earnings_direction(row["actual"], row["forecast"])
        if direction is None:
            continue
        result[symbol] = EventDirection(
            direction,
            f"{row['source']}:earnings",
            _event_ref(row["event_uuid"]) or _digest_ref("me", str(row["id"])),
            observed_at,
            received_at,
        )


async def event_direction(
    db: AsyncSession,
    symbols: Iterable[str],
    market: Market,
    cutoff: datetime,
    *,
    toss_counts: dict[str, int] | None = None,
) -> dict[str, EventDirection]:
    """Direction input for ``symbols`` as provable at ``cutoff``.

    Returns one entry per requested symbol; ``MISSING`` means no source
    answered at the cutoff (it is never an explicit neutral). Markets without a
    source (``upbit`` and the USD-M futures market) return all missing.
    """
    requested = sorted({symbol for symbol in symbols if symbol})
    result = dict.fromkeys(requested, MISSING)
    if not requested or market not in ("kr", "us"):
        return result
    zone = _LOCAL_ZONE[market]
    day = cutoff.astimezone(zone).date()
    if market == "kr":
        await _apply_toss(db, requested, result, cutoff, day, toss_counts)
        await _apply_kr_analyst(db, requested, result, cutoff, day, zone)
    else:
        await _apply_us_analyst(db, requested, result, cutoff, day)
        await _apply_us_insight(db, requested, result, cutoff, day)
        await _apply_earnings(db, requested, result, cutoff, day)
    return result
