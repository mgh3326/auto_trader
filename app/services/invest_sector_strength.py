"""Sector strength from settled daily bars and append-only projections."""

from __future__ import annotations

import hashlib
import json
import logging
import time
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from statistics import mean
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import TypeAdapter
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.schemas.invest_sector_strength import (
    SectorLeader,
    SectorMetric,
    SectorStrengthMarket,
    SectorStrengthResponse,
    SectorStrengthRow,
)
from app.services.daily_candles.settlement import KR_DAILY_SETTLEMENT
from app.services.market_events.session_calendar import (
    regular_session_bounds,
    trading_sessions_in_range,
)

logger = logging.getLogger(__name__)

_PERIODS = {"1w": 5, "1m": 21, "3m": 63, "6m": 126, "1y": 252}
_SCORE_WEIGHTS = {"1m": 0.15, "3m": 0.25, "6m": 0.30, "1y": 0.30}
_MIN_RETURN_COVERAGE = 0.70
_MIN_SECTOR_COVERAGE = {"kr": 0.60, "us": 0.75}
_MIN_SECTORS = 3
_MAX_ANCHOR_GAP_SESSIONS = 3
# Replaced by a point-in-time storage filter in ``sector_strength_at``.
_KNOWN_FILTER = "/* known_filter */"

_MARKET_SQL: dict[str, str] = {
    "kr": """
        SELECT u.symbol, u.name AS symbol_name,
               s.source_key AS sector_key,
               COALESCE(s.name_kr, s.name_en, s.source_key) AS sector_name,
               b.session_date, b.close_price, b.return_price, b.ingested_at
        FROM public.kr_symbol_universe AS u
        LEFT JOIN public.symbol_sectors AS s
          ON s.id = u.sector_id AND s.market = 'kr'
        LEFT JOIN LATERAL (
            SELECT (c.time AT TIME ZONE 'Asia/Seoul')::date AS session_date,
                   c.close AS close_price, c.close AS return_price,
                   c.ingested_at
            FROM public.kr_candles_1d AS c
            WHERE c.symbol = u.symbol AND c.venue = 'KRX' /* known_filter */
            ORDER BY c.time DESC
            LIMIT 300
        ) AS b ON s.id IS NOT NULL
        WHERE u.is_active IS TRUE
    """,
    "us": """
        SELECT u.symbol, COALESCE(NULLIF(u.name_en, ''), u.name_kr, u.symbol) AS symbol_name,
               s.source_key AS sector_key,
               COALESCE(s.name_kr, s.name_en, s.source_key) AS sector_name,
               b.session_date, b.close_price, b.return_price, b.ingested_at
        FROM public.us_symbol_universe AS u
        LEFT JOIN public.symbol_sectors AS s
          ON s.id = u.sector_id AND s.market = 'us'
        LEFT JOIN LATERAL (
            SELECT b.session_date, b.close_price,
                   CASE WHEN bool_and(b.adj_close IS NOT NULL) OVER ()
                        THEN b.adj_close ELSE b.close_price END AS return_price,
                   b.ingested_at
            FROM (
                SELECT (c.time AT TIME ZONE 'UTC')::date AS session_date,
                       c.close AS close_price, c.adj_close, c.ingested_at
                FROM public.us_candles_1d AS c
                WHERE c.symbol = u.symbol AND c.exchange = u.exchange /* known_filter */
                ORDER BY c.time DESC
                LIMIT 300
            ) AS b
        ) AS b ON s.id IS NOT NULL
        WHERE u.is_active IS TRUE AND u.is_common_stock IS TRUE
    """,
}
# The rows are deliberately left unordered: sorting ~700k rows spilled to disk,
# and nothing downstream depends on row order (members are keyed by symbol,
# bars by session date, and every ranking carries its own tie-breaks).


@dataclass(slots=True)
class _Member:
    symbol: str
    name: str
    sector_key: str | None
    sector_name: str | None
    bars: dict[date, tuple[float, float]] = field(default_factory=dict)
    # When each bar's current value was first stored. Only the point-in-time
    # read fills this; the /invest projection does not need it.
    received: dict[date, datetime] = field(default_factory=dict)


async def _begin_read_only(db: AsyncSession) -> None:
    await db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
    result = await db.execute(text("SHOW transaction_read_only"))
    if str(result.scalar_one()).lower() != "on":
        raise RuntimeError("sector strength requires a read-only transaction")


async def build_sector_strength(db: AsyncSession) -> SectorStrengthResponse:
    """Read current KR and coverage-qualified US sector strength."""
    await _begin_read_only(db)
    markets = []
    for market in ("kr", "us"):
        stored = await _read_daily(db, market)
        if stored is not None:
            markets.append(SectorStrengthMarket.model_validate(stored))
            continue
        logger.info(
            "sector strength daily missing market=%s reader=view; computing live",
            market,
        )
        result = await db.execute(text(_MARKET_SQL[market]))
        markets.append(_build_market(market, result.mappings().all()))
    return SectorStrengthResponse(
        markets=markets,
        score_definition=(
            "각 섹터의 구성 종목 동일가중 1m·3m·6m·1y 수익률을 시장 내 섹터 백분위로 바꾼 뒤 "
            "각각 15%·25%·30%·30% 가중 평균한 0–100 점수; 높을수록 상대 강도 우위"
        ),
        return_definition="1w/1m/3m/6m/1y는 5/21/63/126/252 거래 세션 수익률, YTD는 전년도 마지막 세션 종가 대비",
    )


def _build_market(market: str, rows: list[Any]) -> SectorStrengthMarket:
    return _market_from_members(market, _read_members(rows))


def _read_members(rows: Sequence[Any]) -> dict[str, _Member]:
    members: dict[str, _Member] = {}
    for row in rows:
        symbol = str(row["symbol"])
        member = members.get(symbol)
        if member is None:
            member = _Member(
                symbol=symbol,
                name=str(row["symbol_name"] or symbol),
                sector_key=str(row["sector_key"]) if row["sector_key"] else None,
                sector_name=str(row["sector_name"]) if row["sector_name"] else None,
            )
            members[symbol] = member
        session_date = row["session_date"]
        if session_date is not None:
            close = _positive_float(row["close_price"])
            return_price = _positive_float(row["return_price"])
            if close is not None and return_price is not None:
                member.bars[session_date] = (close, return_price)
                ingested = row.get("ingested_at")
                if isinstance(ingested, datetime):
                    member.received[session_date] = ingested
    return members


def _market_from_members(
    market: str, members: dict[str, _Member]
) -> SectorStrengthMarket:
    total = len(members)
    mapped = [m for m in members.values() if m.sector_key is not None]
    coverage = len(mapped) / total if total else None
    sectors: dict[str, list[_Member]] = defaultdict(list)
    for member in mapped:
        sectors[member.sector_key or ""].append(member)
    if not total or not any(m.bars for m in members.values()):
        return SectorStrengthMarket(
            market=market,
            state="no_data",
            reason="daily_bars_unavailable",
            as_of=None,
            mapped_coverage_pct=coverage,
            sectors=[],
        )
    if coverage is None or coverage < _MIN_SECTOR_COVERAGE[market]:
        return SectorStrengthMarket(
            market=market,
            state="insufficient_sector_coverage",
            reason="symbol_sector_mapping_below_threshold",
            as_of=None,
            mapped_coverage_pct=coverage,
            sectors=[],
        )
    if len(sectors) < _MIN_SECTORS:
        return SectorStrengthMarket(
            market=market,
            state="insufficient_sector_coverage",
            reason="not_enough_mapped_sectors",
            as_of=None,
            mapped_coverage_pct=coverage,
            sectors=[],
        )

    observed_sessions = sorted({d for member in members.values() for d in member.bars})
    sessions = (
        trading_sessions_in_range(market, observed_sessions[0], observed_sessions[-1])
        if observed_sessions
        else []
    )
    if not sessions:
        return SectorStrengthMarket(
            market=market,
            state="no_data",
            reason=(
                "daily_bars_unavailable"
                if not observed_sessions
                else "session_calendar_unavailable"
            ),
            as_of=None,
            mapped_coverage_pct=coverage,
            sectors=[],
        )
    current_idx = len(sessions) - 1
    prior_idx = current_idx - 20
    as_of = sessions[current_idx]
    current = _sector_observations(sectors, sessions, current_idx)
    current_scores = _score_and_rank(current)
    prior = (
        _sector_observations(sectors, sessions, prior_idx) if prior_idx >= 252 else {}
    )
    prior_scores = _score_and_rank(prior)

    output = []
    for key, group in sectors.items():
        observation = current[key]
        score, rank = current_scores.get(key, (None, None))
        previous_rank = prior_scores.get(key, (None, None))[1]
        rank_delta = (
            previous_rank - rank
            if rank is not None and previous_rank is not None
            else None
        )
        output.append(
            SectorStrengthRow(
                sector_key=key,
                name=group[0].sector_name or key,
                rank=rank,
                rank_change_4w=rank_delta,
                rank_change_reason=None
                if rank_delta is not None
                else "insufficient_history",
                strength_score=SectorMetric(
                    value=score,
                    reason=None if score is not None else observation["score_reason"],
                ),
                returns=observation["returns"],
                above_50d_pct=observation["above_50d_pct"],
                above_50d_members=observation["above_50d_members"],
                member_count=len(group),
                covered_members=observation["current_members"],
                leaders=observation["leaders"],
                leaders_reason=observation["leaders_reason"],
            )
        )
    output.sort(
        key=lambda row: (
            row.rank is None,
            row.rank or 0,
            row.name.casefold(),
            row.sector_key,
        )
    )
    return SectorStrengthMarket(
        market=market,
        state="ready",
        as_of=as_of,
        mapped_coverage_pct=coverage,
        sectors=output,
    )


def _sector_observations(
    sectors: dict[str, list[_Member]], sessions: list[date], as_of_idx: int
) -> dict[str, dict[str, Any]]:
    if as_of_idx < 0:
        return {}
    output: dict[str, dict[str, Any]] = {}
    for key, group in sectors.items():
        as_of_date = sessions[as_of_idx]
        current = [m for m in group if _bar_at(m, sessions, as_of_idx) is not None]
        values: dict[str, SectorMetric] = {}
        means: dict[str, float] = {}
        for period, offset in _PERIODS.items():
            target_idx = as_of_idx - offset
            returns = []
            if target_idx >= 0:
                for member in current:
                    now_bar = _bar_at(member, sessions, as_of_idx)
                    base_bar = _bar_at(member, sessions, target_idx)
                    if now_bar and base_bar:
                        returns.append((now_bar[1] / base_bar[1] - 1) * 100)
            value, reason = _covered_mean(returns, len(group))
            values[period] = SectorMetric(value=value, reason=reason)
            if value is not None:
                means[period] = value

        year_start_idx = next(
            (i for i, d in enumerate(sessions) if d.year == as_of_date.year),
            len(sessions),
        )
        ytd_returns = []
        if year_start_idx <= as_of_idx and year_start_idx > 0:
            for member in current:
                now_bar = _bar_at(member, sessions, as_of_idx)
                base_bar = _bar_at(member, sessions, year_start_idx - 1)
                if now_bar and base_bar:
                    ytd_returns.append((now_bar[1] / base_bar[1] - 1) * 100)
        ytd, ytd_reason = _covered_mean(ytd_returns, len(group))
        values["ytd"] = SectorMetric(value=ytd, reason=ytd_reason)

        above = 0
        sma_members = 0
        leaders = []
        has_current_session_bar = False
        for member in group:
            latest = _bar_at(member, sessions, as_of_idx)
            if latest is None:
                continue
            bars = _member_bars_through(member, sessions, as_of_idx)
            if len(bars) >= 50:
                sma = mean(price[0] for price in bars[-50:])
                if bars[-1][0] > sma:
                    above += 1
                sma_members += 1
            current_bar = member.bars.get(as_of_date)
            previous_bar = (
                member.bars.get(sessions[as_of_idx - 1]) if as_of_idx > 0 else None
            )
            if current_bar is not None:
                has_current_session_bar = True
            if current_bar is not None and previous_bar is not None:
                leaders.append(
                    SectorLeader(
                        symbol=member.symbol,
                        name=member.name,
                        day_change_pct=(current_bar[0] / previous_bar[0] - 1) * 100,
                    )
                )
        above_metric = SectorMetric(
            value=above / sma_members * 100
            if sma_members / len(group) >= _MIN_RETURN_COVERAGE
            else None,
            reason=None
            if sma_members / len(group) >= _MIN_RETURN_COVERAGE
            else "insufficient_coverage",
        )
        leaders.sort(key=lambda leader: (-leader.day_change_pct, leader.symbol))
        output[key] = {
            "returns": values,
            "means": means,
            "current_members": len(current),
            "above_50d_pct": above_metric,
            "above_50d_members": sma_members,
            "leaders": leaders[:3],
            "leaders_reason": (
                None
                if leaders
                else "no_previous_session_bars"
                if has_current_session_bar
                else "no_current_session_bars"
            ),
            "score_reason": "insufficient_history"
            if not all(period in means for period in _SCORE_WEIGHTS)
            else "not_enough_sectors",
        }
    return output


def _score_and_rank(
    observations: dict[str, dict[str, Any]],
) -> dict[str, tuple[float | None, int | None]]:
    per_period: dict[str, dict[str, float]] = {}
    for period in _SCORE_WEIGHTS:
        per_period[period] = {
            key: row["means"][period]
            for key, row in observations.items()
            if period in row["means"]
        }
    percentiles: dict[str, dict[str, float]] = {}
    for period, values in per_period.items():
        if len(values) < _MIN_SECTORS:
            percentiles[period] = {}
            continue
        ordered = sorted(values.items(), key=lambda item: (item[1], item[0]))
        n = len(ordered)
        percentiles[period] = {
            key: 100
            * (
                (
                    sum(v < value for v in values.values())
                    + (sum(v == value for v in values.values()) - 1) / 2
                )
                / (n - 1)
            )
            for key, value in ordered
        }
    composite: dict[str, float] = {}
    for key in observations:
        if all(key in percentiles[period] for period in _SCORE_WEIGHTS):
            composite[key] = sum(
                percentiles[p][key] * weight for p, weight in _SCORE_WEIGHTS.items()
            )
    if len(composite) < _MIN_SECTORS:
        return dict.fromkeys(observations, (None, None))
    ordered = sorted(composite.items(), key=lambda item: (-item[1], item[0]))
    ranks = {key: i + 1 for i, (key, _) in enumerate(ordered)}
    return {key: (composite.get(key), ranks.get(key)) for key in observations}


def _covered_mean(
    values: list[float], member_count: int
) -> tuple[float | None, str | None]:
    if member_count == 0:
        return None, "no_members"
    if len(values) / member_count < _MIN_RETURN_COVERAGE:
        return None, "insufficient_coverage" if values else "insufficient_history"
    return mean(values), None


def _bar_at(
    member: _Member, sessions: list[date], idx: int
) -> tuple[float, float] | None:
    if idx < 0 or idx >= len(sessions):
        return None
    for offset in range(_MAX_ANCHOR_GAP_SESSIONS + 1):
        candidate_idx = idx - offset
        if candidate_idx < 0:
            break
        bar = member.bars.get(sessions[candidate_idx])
        if bar is not None:
            return bar
    return None


def _member_bars_through(
    member: _Member, sessions: list[date], idx: int
) -> list[tuple[float, float]]:
    return [member.bars[d] for d in sessions[: idx + 1] if d in member.bars]


def _positive_float(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if result > 0 and result < float("inf") else None


@dataclass(frozen=True)
class SectorStrengthPoint:
    sector_key: str
    score: Decimal
    observed_at: datetime


@dataclass(frozen=True)
class SectorStrengthSnapshot:
    """Sector strength as it could be known at one instant.

    ``state`` mirrors the /invest projection: a market that fails the coverage
    gate has no points at all, so callers never guess a sector score.
    """

    market: str
    state: str
    reason: str | None
    as_of: date | None
    event_at: datetime | None
    points: dict[str, SectorStrengthPoint]
    first_stored_session: date | None
    loaded_symbols: frozenset[str] = frozenset()


_SNAPSHOT_ADAPTER = TypeAdapter(SectorStrengthSnapshot)

_LOCK_DAILY_SQL = """
    SELECT pg_advisory_xact_lock(hashtextextended('sector_strength_daily:' || :market, 0))
"""
_PUBLICATION_ORDER = "session_date DESC, published_at DESC, publication_id DESC"
_LATEST_DAILY_SQL = f"""
    SELECT d.market_view
    FROM (
        SELECT market, session_date, input_fingerprint
        FROM public.sector_strength_daily_publications
        WHERE market = :market
        ORDER BY {_PUBLICATION_ORDER}
        LIMIT 1
    ) p
    JOIN public.sector_strength_daily d USING (market, session_date, input_fingerprint)
"""
_PIT_DAILY_SQL = f"""
    SELECT d.scoring_snapshot
    FROM (
        SELECT market, session_date, input_fingerprint
        FROM public.sector_strength_daily_publications
        WHERE market = :market
          AND session_date <= :settled_through AND published_at < :known_at
        ORDER BY {_PUBLICATION_ORDER}
        LIMIT 1
    ) p
    JOIN public.sector_strength_daily d USING (market, session_date, input_fingerprint)
"""
_CURRENT_FINGERPRINT_SQL = f"""
    SELECT input_fingerprint FROM public.sector_strength_daily_publications
    WHERE market = :market AND session_date = :session_date
    ORDER BY {_PUBLICATION_ORDER}
    LIMIT 1
"""
_DAILY_EXISTS_SQL = """
    SELECT EXISTS (
        SELECT 1 FROM public.sector_strength_daily
        WHERE market = :market AND session_date = :session_date
          AND input_fingerprint = :fingerprint
    )
"""
_INSERT_DAILY_SQL = """
    INSERT INTO public.sector_strength_daily
        (market, session_date, input_fingerprint, market_view, scoring_snapshot)
    VALUES (:market, :session_date, :fingerprint,
            CAST(:view AS jsonb), CAST(:snapshot AS jsonb))
"""
_PUBLISH_DAILY_SQL = """
    INSERT INTO public.sector_strength_daily_publications
        (market, session_date, input_fingerprint)
    VALUES (:market, :session_date, :fingerprint)
"""


async def _read_daily(
    db: AsyncSession,
    market: str,
    *,
    known_at: datetime | None = None,
    settled_through: date | None = None,
) -> Any:
    if known_at is None:
        result = await db.execute(text(_LATEST_DAILY_SQL), {"market": market})
    else:
        result = await db.execute(
            text(_PIT_DAILY_SQL),
            {
                "market": market,
                "known_at": known_at,
                "settled_through": settled_through,
            },
        )
    return result.scalar_one_or_none()


async def store_sector_strength_daily(db: AsyncSession, market: str) -> date | None:
    """Build the latest settled session in a fresh transaction; caller commits."""
    if market not in _MARKET_SQL:
        raise ValueError(f"unsupported sector strength market: {market}")
    # READ COMMITTED takes a new snapshot for the source SELECT after the
    # lock has been granted. That single query supplies the fingerprint and
    # the calculation inputs, including mapping and prior-session backfills.
    await db.execute(text("SET TRANSACTION ISOLATION LEVEL READ COMMITTED"))
    await db.execute(text(_LOCK_DAILY_SQL), {"market": market})
    clock = await db.execute(text("SELECT clock_timestamp()"))
    known_at = clock.scalar_one()
    through = _settled_through(market, known_at)
    if through is None:
        return None
    sessions = trading_sessions_in_range(
        market, through - timedelta(days=_SETTLEMENT_LOOKBACK_DAYS), through
    )
    if not sessions:
        return None
    session_date = sessions[-1]
    rows = await _read_projection_rows(db, market, known_at, session_date)
    fingerprint = _projection_fingerprint(rows)
    key = {"market": market, "session_date": session_date}
    current = await db.execute(text(_CURRENT_FINGERPRINT_SQL), key)
    if current.scalar_one_or_none() == fingerprint:
        return None
    params = key | {"fingerprint": fingerprint}
    exists = await db.execute(text(_DAILY_EXISTS_SQL), params)
    if not exists.scalar_one():
        view, snapshot = _projection_from_rows(market, rows, known_at)
        await db.execute(
            text(_INSERT_DAILY_SQL),
            params
            | {
                "view": view.model_dump_json(),
                "snapshot": _SNAPSHOT_ADAPTER.dump_json(snapshot).decode(),
            },
        )
    await db.execute(text(_PUBLISH_DAILY_SQL), params)
    return session_date


def _projection_fingerprint(rows: Sequence[Any]) -> str:
    """Hash the full input multiset, independent of the database row order."""
    fields = (
        "symbol",
        "symbol_name",
        "sector_key",
        "sector_name",
        "session_date",
        "close_price",
        "return_price",
        "ingested_at",
    )
    row_hashes = sorted(
        hashlib.sha256(
            json.dumps([row[key] for key in fields], default=str).encode()
        ).digest()
        for row in rows
    )
    return hashlib.sha256(b"".join(row_hashes)).hexdigest()


async def refresh_sector_strength_daily(market: str) -> date | None:
    """Open a dedicated writer transaction after upstream candle commits."""
    from app.core.db import AsyncSessionLocal

    async with AsyncSessionLocal.begin() as db:
        return await store_sector_strength_daily(db, market)


def _settlement_at(market: str, day: date) -> datetime | None:
    """When a session's daily values settle: KR 20:00 KST, US XNYS close."""
    if market == "kr":
        return datetime.combine(day, KR_DAILY_SETTLEMENT, ZoneInfo("Asia/Seoul"))
    bounds = regular_session_bounds("us", day)
    return bounds[1] if bounds else None


# The session-date expression each market's SQL selects, reused to bound the
# rows by settlement before the adjusted-price window and its LIMIT.
_SESSION_DATE_SQL = {
    "kr": "(c.time AT TIME ZONE 'Asia/Seoul')::date",
    "us": "(c.time AT TIME ZONE 'UTC')::date",
}
_SETTLEMENT_LOOKBACK_DAYS = 14


def _settled_through(market: str, known_at: datetime) -> date | None:
    """Latest session day whose settlement is strictly before ``known_at``.

    Settlement is monotonic in the session day, so walking back from the
    cutoff's local day finds it. ``None`` means the calendar cannot resolve
    one; the caller then reports the source as unavailable instead of reading.
    """
    zone = ZoneInfo("Asia/Seoul") if market == "kr" else UTC
    day = known_at.astimezone(zone).date()
    for _ in range(_SETTLEMENT_LOOKBACK_DAYS):
        settled = _settlement_at(market, day)
        if settled is not None and settled < known_at:
            return day
        day -= timedelta(days=1)
    return None


# --- live reuse --------------------------------------------------------------
#
# The change follower asks for the same market every few minutes while nothing
# underneath has changed. ``sector_strength_at`` therefore keeps the last
# snapshot per market and returns it when a cheap probe proves the inputs are
# the same. The probe is bounded: it never reads the 300-bar window itself.
#
# What the probe can and cannot see (no index on ``ingested_at`` exists):
#   * newly stored or rewritten bars of the last ``_FINGERPRINT_LOOKBACK_DAYS``
#     days, through ``max(ingested_at)`` over the ``time`` index range;
#   * any rewrite of an older bar that went through the repository, through the
#     highest id of the append-only revision table;
#   * a changed active-universe or sector mapping.
# A write that bypasses the repository and touches only an older bar is not
# visible, so an entry also expires after ``_REUSE_MAX_AGE_SECONDS`` and is tied
# to ``settled_through`` (it cannot outlive a session in any case).
_FINGERPRINT_LOOKBACK_DAYS = 7
_REUSE_MAX_AGE_SECONDS = 3600.0

_FINGERPRINT_SQL: dict[str, str] = {
    "kr": """
        /* sector_fingerprint */
        SELECT
          (SELECT max(c.ingested_at) FROM public.kr_candles_1d AS c
            WHERE c.venue = 'KRX' AND c.time >= :recent_from
              AND c.ingested_at < :known_at
              AND (c.time AT TIME ZONE 'Asia/Seoul')::date <= :settled_through
          ) AS max_ingested,
          (SELECT max(r.id) FROM public.kr_candles_1d_revisions AS r) AS revision_id,
          (SELECT md5(string_agg(
                    jsonb_build_array(u.symbol, u.name, s.source_key,
                                      s.name_kr, s.name_en)::text, ',' ORDER BY u.symbol))
             FROM public.kr_symbol_universe AS u
             LEFT JOIN public.symbol_sectors AS s
               ON s.id = u.sector_id AND s.market = 'kr'
            WHERE u.is_active IS TRUE
          ) AS mapping
    """,
    "us": """
        /* sector_fingerprint */
        SELECT
          (SELECT max(c.ingested_at) FROM public.us_candles_1d AS c
            WHERE c.time >= :recent_from
              AND c.ingested_at < :known_at
              AND (c.time AT TIME ZONE 'UTC')::date <= :settled_through
          ) AS max_ingested,
          (SELECT max(r.id) FROM public.us_candles_1d_revisions AS r) AS revision_id,
          (SELECT md5(string_agg(
                    jsonb_build_array(u.symbol, u.exchange, u.name_en, u.name_kr,
                                      s.source_key, s.name_kr, s.name_en)::text,
                    ',' ORDER BY u.symbol, u.exchange))
             FROM public.us_symbol_universe AS u
             LEFT JOIN public.symbol_sectors AS s
               ON s.id = u.sector_id AND s.market = 'us'
            WHERE u.is_active IS TRUE AND u.is_common_stock IS TRUE
          ) AS mapping
    """,
}


@dataclass(frozen=True)
class _CacheEntry:
    settled_through: date
    fingerprint: tuple[Any, Any, Any]
    known_at: datetime
    stored_at: float
    snapshot: SectorStrengthSnapshot


_CACHE: dict[str, _CacheEntry] = {}


def clear_sector_strength_cache() -> None:
    _CACHE.clear()


async def _fingerprint(
    db: AsyncSession, market: str, known_at: datetime, settled_through: date
) -> tuple[Any, Any, Any]:
    recent_from = datetime.combine(
        settled_through - timedelta(days=_FINGERPRINT_LOOKBACK_DAYS),
        datetime.min.time(),
        tzinfo=UTC,
    )
    result = await db.execute(
        text(_FINGERPRINT_SQL[market]),
        {
            "known_at": known_at,
            "settled_through": settled_through,
            "recent_from": recent_from,
        },
    )
    row = result.mappings().one()
    return (row["max_ingested"], row["revision_id"], row["mapping"])


async def sector_strength_at(
    db: AsyncSession, market: str, *, known_at: datetime
) -> SectorStrengthSnapshot:
    """Sector strength from the last eligible daily snapshot or the live fallback.

    The snapshot must have been computed strictly before ``known_at`` and its
    session must have settled by that cutoff. On a miss, only the last stored
    value of each bar is read (the same columns the
    /invest view uses). Rows are bounded in SQL by ``ingested_at`` and by a
    settled-through session day, so a bar stored after the cutoff, or one whose
    session had not settled, never reaches the adjusted-price window or its
    LIMIT. The Python pass below repeats the per-bar check.

    Live calls reuse the previous snapshot while the settled session, the
    stored bars and the sector mapping are unchanged (see the probe above). A
    cutoff older than the cached one is a replay and is always computed from
    the bars; it neither reads nor replaces the live entry.
    """
    if market not in _MARKET_SQL:
        raise ValueError(f"unsupported sector strength market: {market}")
    if known_at.utcoffset() is None:
        raise ValueError("known_at must include a timezone")
    settled_through = _settled_through(market, known_at)
    if settled_through is None:
        return SectorStrengthSnapshot(
            market, "no_data", "session_calendar_unavailable", None, None, {}, None
        )
    stored = await _read_daily(
        db, market, known_at=known_at, settled_through=settled_through
    )
    if stored is not None:
        return _SNAPSHOT_ADAPTER.validate_python(stored)
    logger.info(
        "sector strength daily missing market=%s reader=pit; computing live", market
    )
    entry = _CACHE.get(market)
    if entry is not None and known_at < entry.known_at:
        return await _compute(db, market, known_at, settled_through)
    # The probe runs before the bars are read, so a bar stored in between only
    # makes the next probe differ (a spare recompute), never a stale reuse.
    fingerprint = await _fingerprint(db, market, known_at, settled_through)
    if (
        entry is not None
        and entry.settled_through == settled_through
        and entry.fingerprint == fingerprint
        and time.monotonic() - entry.stored_at < _REUSE_MAX_AGE_SECONDS
    ):
        return entry.snapshot
    snapshot = await _compute(db, market, known_at, settled_through)
    _CACHE[market] = _CacheEntry(
        settled_through, fingerprint, known_at, time.monotonic(), snapshot
    )
    return snapshot


async def _compute(
    db: AsyncSession, market: str, known_at: datetime, settled_through: date
) -> SectorStrengthSnapshot:
    rows = await _read_projection_rows(db, market, known_at, settled_through)
    _, snapshot = _projection_from_rows(market, rows, known_at)
    return snapshot


async def _read_projection_rows(
    db: AsyncSession, market: str, known_at: datetime, settled_through: date
) -> Sequence[Any]:
    sql = _MARKET_SQL[market].replace(
        _KNOWN_FILTER,
        "AND c.ingested_at < :known_at "
        f"AND {_SESSION_DATE_SQL[market]} <= :settled_through",
    )
    result = await db.execute(
        text(sql),
        {"known_at": known_at, "settled_through": settled_through},
    )
    return result.mappings().all()


def _projection_from_rows(
    market: str, rows: Sequence[Any], known_at: datetime
) -> tuple[SectorStrengthMarket, SectorStrengthSnapshot]:
    loaded_symbols = frozenset(
        row["symbol"] for row in rows if row["session_date"] is not None
    )
    members = _read_members(rows)
    for member in members.values():
        for day in list(member.bars):
            settled = _settlement_at(market, day)
            received = member.received.get(day)
            if (
                settled is None
                or settled >= known_at
                or received is None
                or received >= known_at
            ):
                member.bars.pop(day, None)
                member.received.pop(day, None)
    view = _market_from_members(market, members)
    return view, _snapshot_from_members(market, view, members, loaded_symbols)


def _snapshot_from_members(
    market: str,
    view: SectorStrengthMarket,
    members: dict[str, _Member],
    loaded_symbols: frozenset[str],
) -> SectorStrengthSnapshot:
    first_stored = min(
        (day for member in members.values() for day in member.bars), default=None
    )
    event_at = _settlement_at(market, view.as_of) if view.as_of else None
    if view.state != "ready" or view.as_of is None or event_at is None:
        return SectorStrengthSnapshot(
            market,
            view.state,
            view.reason,
            None,
            None,
            {},
            first_stored,
            loaded_symbols,
        )
    groups: dict[str, list[_Member]] = defaultdict(list)
    for member in members.values():
        if member.sector_key is not None:
            groups[member.sector_key].append(member)
    points: dict[str, SectorStrengthPoint] = {}
    for sector in view.sectors:
        if sector.strength_score.value is None:
            continue
        group = groups.get(sector.sector_key, [])
        received = max(
            (
                stamp
                for member in group
                for day, stamp in member.received.items()
                if day <= view.as_of
            ),
            default=None,
        )
        if received is None:
            continue
        point = SectorStrengthPoint(
            sector.sector_key,
            Decimal(str(sector.strength_score.value)),
            received,
        )
        for member in group:
            points[member.symbol] = point
    return SectorStrengthSnapshot(
        market,
        view.state,
        view.reason,
        view.as_of,
        event_at,
        points,
        first_stored,
        loaded_symbols,
    )
