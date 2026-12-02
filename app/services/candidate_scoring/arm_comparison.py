"""hk 7590: read stored scores and evidence, build the A/B/C arm comparison.

Read-only. Every statement is a SELECT (scoring runs, the early-detection
journal, market events, news links, account snapshots, stored Upbit books) or a
Redis XRANGE on ``quotes:toss``; the caller owns a READ ONLY transaction. Stored
scores and journal rows are never written. The rules live in ``arm_rules``.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.candidate_scoring import arm_rules as r
from app.services.candidate_scoring.inputs import _HOLDINGS_INCOMPLETE, _holding_market
from app.services.market_events.session_calendar import (
    next_trading_session,
    previous_trading_session,
    regular_session_bounds,
)
from app.services.quotes_consumer.stream import parse_quote_entry
from app.services.quotes_consumer.types import DroppedEntry
from app.services.retro_v1.symbol_event_versions import (
    StoredEvent,
    StoredRevision,
    resolve_version,
)
from app.services.us_premarket_forward.rules import benzinga_release_instant

ZONES = {"kr": "Asia/Seoul", "us": "America/New_York"}
STREAM_KEY = "quotes:toss"
STREAM_SCAN_LIMIT = 5000
STREAM_SESSION = {"kr": "krx_regular", "us": "us_regular"}
UPBIT_BANDS_BP = (10, 25)
_EXACT_PRECISION = frozenset({"second", "minute", "datetime"})

# ---- stored decisions ------------------------------------------------------

_RUNS = text("""
    SELECT id, market, session, cutoff_at, payload
    FROM review.candidate_scoring_runs
    WHERE market = :market AND cutoff_at >= :start AND cutoff_at < :end
    ORDER BY cutoff_at, id
    LIMIT :limit
""")
_DETECTIONS = text("""
    SELECT symbol, rule, session_date, detected_at, payload
    FROM review.candidate_early_detections
    WHERE market = :market AND detected_at >= :start AND detected_at < :end
    ORDER BY detected_at, symbol, rule
    LIMIT :limit
""")

# ---- non-price inputs ------------------------------------------------------

_EVENT_SOURCES: Mapping[str, Mapping[tuple[str, str], str]] = {
    "kr": {
        ("dart", "disclosure"): r.FAMILY_DISCLOSURE,
        ("naver_disclosure", "disclosure"): r.FAMILY_DISCLOSURE,
    },
    "us": {
        ("sec", "disclosure"): r.FAMILY_DISCLOSURE,
        ("benzinga", "earnings"): r.FAMILY_EARNINGS,
    },
    "upbit": {("upbit_notice", "crypto_exchange_notice"): r.FAMILY_NOTICE},
    "binance": {},
}
_EVENT_MARKET = {"kr": "kr", "us": "us", "upbit": "crypto", "binance": "crypto"}

_EVENTS = text("""
    SELECT e.id, e.event_uuid, e.source, e.category, e.market, e.source_event_id,
           e.source_url, e.symbol, e.symbols, e.event_date, e.status,
           e.first_received_at, e.updated_at, e.published_at, e.published_date,
           e.published_offset, e.published_precision, e.revised_at, e.effective_at,
           e.relevance, e.relevance_state, e.relevance_basis,
           e.raw_payload_json->>'rcept_dt' AS receipt_text,
           e.raw_payload_json->>'symbol_resolution_reason' AS symbol_resolution_reason,
           e.raw_payload_json->>'time' AS release_clock,
           e.provider_created_at
    FROM public.market_events e
    WHERE e.market = :market
      AND (e.symbol IN :symbols OR e.symbols && CAST(:symbol_array AS text[]))
      AND e.source IN :sources AND e.category IN :categories
      AND e.event_date BETWEEN :start_day AND :end_day
""").bindparams(
    bindparam("symbols", expanding=True),
    bindparam("sources", expanding=True),
    bindparam("categories", expanding=True),
)
_REVISIONS = text("""
    SELECT source, category, market, source_event_id, revision_seq, observed_at,
           provider_created_at, raw_payload_json
    FROM public.market_event_revisions
    WHERE (source, category, market, source_event_id) IN (
        SELECT * FROM unnest(CAST(:sources AS text[]), CAST(:categories AS text[]),
                             CAST(:markets AS text[]), CAST(:ids AS text[]))
    )
    ORDER BY source, category, market, source_event_id, revision_seq
""")
_NEWS = text("""
    SELECT l.symbol, n.id, n.feed_source, n.published_at, n.published_precision,
           n.first_received_at, n.revised_at, l.first_seen_at, l.status, l.judged_at
    FROM public.symbol_news_relevance l
    JOIN public.news_articles n ON n.id = l.article_id
    WHERE l.market = :market AND l.symbol IN :symbols
      AND (
          n.published_at BETWEEN :floor AND :ceiling
          OR (n.published_at IS NULL AND n.first_received_at BETWEEN :floor AND :ceiling)
      )
""").bindparams(bindparam("symbols", expanding=True))
_PARTITIONS = text("""
    SELECT source, category, market, partition_date, status, finished_at
    FROM public.market_event_ingestion_partitions
    WHERE (source, category, market) IN (
        SELECT * FROM unnest(CAST(:sources AS text[]), CAST(:categories AS text[]),
                             CAST(:markets AS text[]))
    ) AND partition_date BETWEEN :start_day AND :end_day
""")

# ---- account state ---------------------------------------------------------

_ACCOUNTS = text("""
    SELECT DISTINCT ON (account) account, holdings, cash, reasons, observed_at
    FROM review.account_value_snapshots
    WHERE market = 'account' AND observed_at < :cutoff AND created_at < :cutoff
    ORDER BY account, observed_at DESC, id DESC
""")
_ACCOUNT_PREFIXES = {
    "kr": ("kis:", "toss:"),
    "us": ("kis:", "toss:"),
    "upbit": ("upbit:",),
    "binance": (),
}
_CASH_CURRENCY = {"kr": "KRW", "us": "USD", "upbit": "KRW"}

# ---- stored books ----------------------------------------------------------

_UPBIT_NEXT_BOOK = text("""
    SELECT b.best_bid, b.best_ask, b.book_received_at,
           b.payload #> '{book,depth_krw}' AS depth,
           CAST(b.payload #>> '{book,exchange_time}' AS timestamptz) AS event_at
    FROM public.upbit_exec_candidate_rows b
    JOIN public.upbit_exec_candidate_snapshots s ON s.id = b.snapshot_id
    WHERE b.market = :symbol AND b.book_received_at BETWEEN :at AND :until
      AND NOT ('stale_book' = ANY(b.reasons))
      AND CAST(b.payload #>> '{book,exchange_time}' AS timestamptz) >= :at
    ORDER BY b.book_received_at, b.snapshot_id
    LIMIT 1
""")


def _aware(value: object) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    if value.utcoffset() is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _decimal(value: object) -> Decimal | None:
    if value is None:
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def local_day(market: str, instant: datetime) -> date:
    zone = ZONES.get(market)
    return instant.astimezone(ZoneInfo(zone) if zone else UTC).date()


def event_window_start(market: str, decision: datetime) -> datetime:
    """Start of the event window ``(start, decision]``.

    Equities: the regular close before the decision (today's close once the
    decision is at or after it). Crypto, or an unknown calendar: 24 hours.
    """
    if market in ZONES:
        day = local_day(market, decision)
        today = regular_session_bounds(market, day)
        if today is not None and decision >= today[1]:
            return today[1]
        previous = previous_trading_session(market, day)
        bounds = regular_session_bounds(market, previous) if previous else None
        if bounds is not None:
            return bounds[1]
    return decision - r.CRYPTO_EVENT_LOOKBACK


def exit_time(
    source: str, market: str, decision: datetime, horizon: str
) -> tuple[datetime | None, str | None]:
    """Shared exit schedule of every arm; (exit_at, reason when none)."""
    if source == r.SOURCE_DETECTION:
        if market in ZONES:
            bounds = regular_session_bounds(market, local_day(market, decision))
            if bounds is None:
                return None, r.H_CALENDAR_UNKNOWN
            close = bounds[1]
        else:
            start = datetime.combine(decision.astimezone(UTC).date(), time.min, UTC)
            close = start + timedelta(days=1)
        last = close - r.SESSION_EXIT_BEFORE_CLOSE
        if horizon == "session":
            target = last
        else:
            target = decision + timedelta(minutes=r.DETECTION_HORIZON_MINUTES[horizon])
        if target > last or target <= decision:
            return None, r.H_CROSSES_SESSION_END
        return target, None
    sessions = int(horizon.removesuffix("d"))
    if market not in ZONES:
        return decision + timedelta(days=sessions), None
    day: date | None = local_day(market, decision)
    for _ in range(sessions):
        day = next_trading_session(market, day) if day else None
    bounds = regular_session_bounds(market, day) if day else None
    if bounds is None:
        return None, r.H_CALENDAR_UNKNOWN
    return bounds[1] - r.SESSION_EXIT_BEFORE_CLOSE, None


def horizons_for(source: str, market: str) -> tuple[str, ...]:
    if source == r.SOURCE_DETECTION:
        return r.DETECTION_HORIZONS
    return tuple(f"{h}d" for h in r.RUN_HORIZONS[market])


def symbol_variants(market: str, symbol: str) -> set[str]:
    """Symbols an event or news row may carry for one scoring symbol."""
    variants = {symbol}
    if market == "upbit" and symbol.startswith("KRW-"):
        variants.add(symbol.removeprefix("KRW-"))
    if market == "binance" and symbol.endswith("USDT"):
        variants.add(symbol.removesuffix("USDT"))
    return variants


# ---- quotes ----------------------------------------------------------------


class QuoteSource(Protocol):
    async def next_quote(
        self, symbol: str, side_field: str, at: datetime
    ) -> r.QuoteLookup: ...


class NoQuotes:
    def __init__(self, reason: str = "quote_source_unavailable") -> None:
        self.reason = reason

    async def next_quote(
        self, symbol: str, side_field: str, at: datetime
    ) -> r.QuoteLookup:
        return r.QuoteLookup(None, self.reason)


def _entry_ms(entry_id: str) -> int:
    return int(entry_id.split("-", 1)[0])


def first_stream_quote(
    entries: Sequence[tuple[str, Mapping[str, object]]],
    *,
    market: str,
    symbol: str,
    side_field: str,
    at: datetime,
    truncated: bool,
) -> r.QuoteLookup:
    """First orderbook tick of ``symbol`` at or after ``at`` showing ``side_field``.

    A tick is next only when its frame time and the stream's receipt time are
    both at or after ``at``, within ``QUOTE_MAX_DELAY``. A side shown with no
    size is a quote without size; an empty side (zero size) is skipped.
    """
    session = STREAM_SESSION.get(market)
    until = at + r.QUOTE_MAX_DELAY
    for entry_id, fields in entries:
        tick = parse_quote_entry(entry_id, fields)
        if isinstance(tick, DroppedEntry):
            continue
        if tick.symbol != symbol or tick.session != session or tick.kind != "orderbook":
            continue
        try:
            received = datetime.fromtimestamp(_entry_ms(entry_id) / 1000, UTC)
        except (ValueError, OverflowError, OSError):
            continue
        if not at <= tick.ts <= received <= until:
            continue
        price, size = (
            (tick.ask1, tick.ask_qty)
            if side_field == "ask"
            else (tick.bid1, tick.bid_qty)
        )
        if price is None or price <= 0:
            continue
        if size is not None and size <= 0:
            continue
        return r.QuoteLookup(
            r.Quote(
                (r.QuoteTier(price, size),),
                tick.ts,
                received,
                f"{STREAM_KEY}:{entry_id}",
            )
        )
    return r.QuoteLookup(None, "quote_scan_truncated" if truncated else "no_quote")


def stream_window(
    head: Sequence[tuple[str, Mapping[str, object]]],
    entries: Sequence[tuple[str, Mapping[str, object]]],
    *,
    market: str,
    symbol: str,
    side_field: str,
    at: datetime,
) -> r.QuoteLookup:
    """Judge one window read in the same transaction as the stream head.

    When the oldest retained entry is after ``at``, the first quote of the
    window may have been trimmed, so a later quote is never taken for it.
    """
    try:
        oldest = _entry_ms(head[0][0]) if head else None
    except (ValueError, IndexError):
        oldest = None
    if oldest is None or oldest > int(at.timestamp() * 1000):
        return r.QuoteLookup(None, "quote_history_unavailable")
    return first_stream_quote(
        entries,
        market=market,
        symbol=symbol,
        side_field=side_field,
        at=at,
        truncated=len(entries) >= STREAM_SCAN_LIMIT,
    )


class TossStreamQuotes:
    """Next quotes from ``quotes:toss`` (read-only XRANGE, no consumer group)."""

    def __init__(self, redis: Any, market: str) -> None:
        self.redis = redis
        self.market = market

    async def next_quote(
        self, symbol: str, side_field: str, at: datetime
    ) -> r.QuoteLookup:
        start = int(at.timestamp() * 1000)
        end = int((at + r.QUOTE_MAX_DELAY).timestamp() * 1000)
        # MULTI/EXEC: the head and the window come from one stream state, so a
        # trim between two reads cannot hide the first quote of the window.
        async with self.redis.pipeline(transaction=True) as pipe:
            pipe.xrange(STREAM_KEY, "-", "+", count=1)
            pipe.xrange(STREAM_KEY, str(start), str(end), count=STREAM_SCAN_LIMIT)
            head, entries = await pipe.execute()
        return stream_window(
            head,
            entries,
            market=self.market,
            symbol=symbol,
            side_field=side_field,
            at=at,
        )


def upbit_band_quote(row: Mapping[str, Any], side_field: str) -> r.QuoteLookup:
    """Conservative quantity tiers from a stored Upbit book.

    The stored book keeps, per 10 and 25 bp band around the mid, the KRW sum
    of price × size of the levels inside the band, not the level sizes. Each
    tier fills at the band edge with a quantity lower bound: asks sit at or
    below the band cap, so units >= depth / cap; bids sit at or below the best
    bid, so units >= depth / best bid.
    """
    bid, ask = _decimal(row.get("best_bid")), _decimal(row.get("best_ask"))
    depth = row.get("depth") or {}
    received, event_at = (
        _aware(row.get("book_received_at")),
        _aware(row.get("event_at")),
    )
    if (
        bid is None
        or ask is None
        or bid <= 0
        or ask <= bid
        or not received
        or not event_at
    ):
        return r.QuoteLookup(None, "stored_book_unusable")
    mid = (bid + ask) / 2
    prefix = "ask" if side_field == "ask" else "bid"
    tiers = []
    for band in UPBIT_BANDS_BP:
        value = (
            _decimal(depth.get(f"{prefix}_{band}bp"))
            if isinstance(depth, Mapping)
            else None
        )
        if value is None or value < 0:
            continue
        shift = Decimal(band) / Decimal(10_000)
        if prefix == "ask":
            price = mid * (1 + shift)
            units = value / price
        else:
            price = mid * (1 - shift)
            units = value / bid
        tiers.append(r.QuoteTier(price, units))
    if not tiers:
        tiers = [r.QuoteTier(ask if prefix == "ask" else bid, None)]
    return r.QuoteLookup(
        r.Quote(tuple(tiers), event_at, received, "upbit_exec_candidate_rows")
    )


class UpbitStoredBooks:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def next_quote(
        self, symbol: str, side_field: str, at: datetime
    ) -> r.QuoteLookup:
        row = (
            (
                await self.db.execute(
                    _UPBIT_NEXT_BOOK,
                    {"symbol": symbol, "at": at, "until": at + r.QUOTE_MAX_DELAY},
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            return r.QuoteLookup(None, "no_quote")
        return upbit_band_quote(row, side_field)


class CachedQuotes:
    def __init__(self, inner: QuoteSource) -> None:
        self.inner = inner
        self.cache: dict[tuple[str, str, datetime], r.QuoteLookup] = {}

    async def next_quote(
        self, symbol: str, side_field: str, at: datetime
    ) -> r.QuoteLookup:
        key = (symbol, side_field, at)
        if key not in self.cache:
            self.cache[key] = await self.inner.next_quote(symbol, side_field, at)
        return self.cache[key]


# ---- reads -----------------------------------------------------------------


@dataclass(frozen=True)
class StoredDecision:
    source: str
    group: str
    key: str
    market: str
    session: str
    side: str
    symbol: str
    decision_at: datetime
    row: Mapping[str, Any]
    weights: Mapping[str, Any]
    stored_score: str | None


def decisions_from_run(run: Mapping[str, Any]) -> list[StoredDecision]:
    payload = run["payload"] or {}
    cutoff = _aware(run["cutoff_at"])
    out = []
    for side, score_field in (("buy", "buy_strength"), ("sell", "reduce_basis")):
        weights = (payload.get("rules") or {}).get(side) or {}
        for row in payload.get(side) or []:
            stratum = (
                "add_on" if side == "buy" and row.get("row_kind") == "add_on" else side
            )
            out.append(
                StoredDecision(
                    r.SOURCE_RUN,
                    f"run:{run['id']}:{stratum}",
                    f"run:{run['id']}:{stratum}:{row['symbol']}",
                    run["market"],
                    run["session"],
                    side,
                    row["symbol"],
                    cutoff,
                    row,
                    weights,
                    row.get(score_field),
                )
            )
    return out


def decision_from_detection(row: Mapping[str, Any], market: str) -> StoredDecision:
    payload = row["payload"] or {}
    side = "buy" if row["rule"].startswith("scored_buy") else "sell"
    detected = _aware(row["detected_at"])
    return StoredDecision(
        r.SOURCE_DETECTION,
        f"detection:{market}:{detected.isoformat()}:{side}",
        f"detection:{market}:{row['session_date']}:{row['symbol']}:{row['rule']}",
        market,
        "regular" if market in ZONES else "continuous",
        side,
        row["symbol"],
        detected,
        payload.get("candidate") or {},
        payload.get("rules") or {},
        payload.get("score"),
    )


@dataclass(frozen=True)
class SourceCoverage:
    """How much of the requested window a capped read covers."""

    rows: int
    truncated: bool
    effective_end: datetime | None  # exclusive; the requested end when complete

    def as_dict(self) -> dict[str, object]:
        return {
            "rows": self.rows,
            "truncated": self.truncated,
            "effective_end": None
            if self.effective_end is None
            else self.effective_end.isoformat(),
        }


def cut_whole_groups(
    rows: Sequence[Mapping[str, Any]], limit: int, key: str, end: datetime
) -> tuple[list[Mapping[str, Any]], SourceCoverage]:
    """Keep at most ``limit`` rows ordered by ``key`` without splitting a group.

    ``rows`` holds up to ``limit + 1`` rows. When the cap is hit, every row
    sharing the first excluded ``key`` value is dropped too, so a decision
    group (one cutoff or one detection time) is either complete or absent, and
    the effective window ends at that value.
    """
    if len(rows) <= limit:
        return list(rows), SourceCoverage(len(rows), False, end)
    boundary = rows[limit][key]
    kept = [row for row in rows[:limit] if row[key] < boundary]
    return kept, SourceCoverage(len(kept), True, _aware(boundary))


async def load_decisions(
    db: AsyncSession,
    market: str,
    start: datetime,
    end: datetime,
    sources: Sequence[str],
    limit: int,
) -> tuple[list[StoredDecision], dict[str, SourceCoverage]]:
    out: list[StoredDecision] = []
    coverage: dict[str, SourceCoverage] = {}
    params = {"market": market, "start": start, "end": end, "limit": limit + 1}
    if r.SOURCE_RUN in sources:
        rows = list((await db.execute(_RUNS, params)).mappings())
        kept, coverage[r.SOURCE_RUN] = cut_whole_groups(rows, limit, "cutoff_at", end)
        for run in kept:
            out.extend(decisions_from_run(run))
    if r.SOURCE_DETECTION in sources:
        rows = list((await db.execute(_DETECTIONS, params)).mappings())
        kept, coverage[r.SOURCE_DETECTION] = cut_whole_groups(
            rows, limit, "detected_at", end
        )
        out.extend(decision_from_detection(row, market) for row in kept)
    return out, coverage


# ---- market events, versioned at the decision -------------------------------


@dataclass(frozen=True)
class EventRecord:
    family: str
    event: StoredEvent
    revisions: tuple[StoredRevision, ...]
    release_clock: str | None  # Benzinga earnings ``time`` of the current row
    provider_created_at: datetime | None


def _day_range(market: str, day: date | None) -> tuple[datetime, datetime] | None:
    if not isinstance(day, date):
        return None
    zone = ZoneInfo(ZONES.get(market, "UTC"))
    start = datetime.combine(day, time.min, zone).astimezone(UTC)
    return start, start + timedelta(days=1)


def event_input_at(
    record: EventRecord, *, market: str, symbol: str, decision: datetime
) -> r.NonPriceInput | None:
    """The input a stored market event gives for ``symbol`` at ``decision``.

    The version known at the decision comes from the retro_v1 point-in-time
    rules (``resolve_version``): the revision log for revisioned sources,
    the last row write for DART (a row rewritten after the decision withholds
    its receipt time; a later symbol backfill proves no link). ``None`` when
    the version links the event to other symbols only or, for Benzinga
    earnings, when the version known then is not a released result.
    """
    event = record.event
    base = {
        "family": record.family,
        "source": event.source,
        "source_id": event.source_event_id or f"market_events:{event.id}",
        "symbol": symbol,
        "first_received_at": _aware(event.first_received_at),
        "revised_at": None,
        "relevance": "direct",
    }
    received = base["first_received_at"]
    if received is None or received > decision:
        # No version existed at the decision; place it by its stored date only.
        return r.NonPriceInput(
            published_at=None,
            published_range=_day_range(market, event.event_date),
            **base,
        )
    candidates = symbol_variants(market, symbol)
    version = resolve_version(event, record.revisions, decision, candidates)
    if version is None:
        return r.NonPriceInput(
            published_at=None,
            published_range=_day_range(market, event.event_date),
            version_state=r.VERSION_UNPROVEN,
            **base,
        )
    if version.symbols is not None and not candidates.intersection(version.symbols):
        return None  # the version known then links other symbols only
    day_range = _day_range(market, version.event_date)
    if version.version_state == r.VERSION_REWRITTEN:
        return r.NonPriceInput(
            published_at=None,
            published_range=day_range,
            version_state=r.VERSION_REWRITTEN,
            **base,
        )
    base["revised_at"] = _aware(version.revised_at)
    publication = version.publication
    published: datetime | None = None
    if event.source == "benzinga" and event.category == "earnings":
        if version.status != "released":
            return None  # a scheduled or tentative entry is not a release
        clock = record.release_clock
        if version.superseded_later:
            payload = next(
                (
                    rev.raw_payload
                    for rev in record.revisions
                    if rev.revision_seq == version.version_seq
                ),
                None,
            )
            clock = payload.get("time") if isinstance(payload, Mapping) else None
        published = benzinga_release_instant(version.event_date, clock)
    elif publication.at is not None and publication.precision in _EXACT_PRECISION:
        published = _aware(publication.at)
    elif not version.superseded_later and publication.precision is None:
        # Insert-only Naver rows and notices carry the provider clock only.
        published = _aware(record.provider_created_at)
    if published is None and publication.day is not None:
        day_range = _day_range(market, publication.day)
    return r.NonPriceInput(
        published_at=published,
        published_range=None if published is not None else day_range,
        **base,
    )


def news_inputs(
    rows: Sequence[Mapping[str, Any]], symbol_of: Mapping[str, str]
) -> list[r.NonPriceInput]:
    out = []
    for row in rows:
        symbol = symbol_of.get(row["symbol"])
        if symbol is None:
            continue
        published = _aware(row.get("published_at"))
        if row.get("published_precision") not in ("second", "minute"):
            published = None
        receipts = [
            v
            for v in (
                _aware(row.get("first_received_at")),
                _aware(row.get("first_seen_at")),
            )
            if v
        ]
        status = row.get("status")
        out.append(
            r.NonPriceInput(
                family=r.FAMILY_NEWS,
                source=str(row.get("feed_source") or "news"),
                source_id=f"news_articles:{row['id']}",
                symbol=symbol,
                published_at=published,
                # The link exists only from its first sighting.
                first_received_at=max(receipts) if len(receipts) == 2 else None,
                revised_at=_aware(row.get("revised_at")),
                relevance=status if status in ("confirmed", "excluded") else "pending",
                relevance_judged_at=_aware(row.get("judged_at")),
            )
        )
    return out


def _stored_event(row: Mapping[str, Any]) -> StoredEvent:
    return StoredEvent(**{name: row[name] for name in StoredEvent.__slots__})


async def load_inputs(
    db: AsyncSession,
    market: str,
    symbols: set[str],
    floor: datetime,
    ceiling: datetime,
) -> tuple[dict[str, list[EventRecord]], list[r.NonPriceInput]]:
    """Market-event records keyed by scoring symbol, and news inputs."""
    if not symbols:
        return {}, []
    symbol_of = {v: s for s in symbols for v in symbol_variants(market, s)}
    records: dict[str, list[EventRecord]] = defaultdict(list)
    families = _EVENT_SOURCES[market]
    if families:
        rows = list(
            (
                await db.execute(
                    _EVENTS,
                    {
                        "market": _EVENT_MARKET[market],
                        "symbols": sorted(symbol_of),
                        "symbol_array": sorted(symbol_of),
                        "sources": sorted({s for s, _ in families}),
                        "categories": sorted({c for _, c in families}),
                        "start_day": floor.date() - timedelta(days=1),
                        "end_day": ceiling.date() + timedelta(days=1),
                    },
                )
            ).mappings()
        )
        keyed = [row for row in rows if row["source_event_id"]]
        log: dict[tuple, list[StoredRevision]] = defaultdict(list)
        if keyed:
            for rev in (
                await db.execute(
                    _REVISIONS,
                    {
                        "sources": [row["source"] for row in keyed],
                        "categories": [row["category"] for row in keyed],
                        "markets": [row["market"] for row in keyed],
                        "ids": [row["source_event_id"] for row in keyed],
                    },
                )
            ).mappings():
                log[
                    (
                        rev["source"],
                        rev["category"],
                        rev["market"],
                        rev["source_event_id"],
                    )
                ].append(
                    StoredRevision(
                        revision_seq=rev["revision_seq"],
                        observed_at=rev["observed_at"],
                        provider_created_at=rev["provider_created_at"],
                        raw_payload=rev["raw_payload_json"],
                    )
                )
        for row in rows:
            family = families.get((row["source"], row["category"]))
            if family is None:
                continue
            linked = {
                symbol_of[s]
                for s in (row["symbol"], *(row["symbols"] or ()))
                if s in symbol_of
            }
            key = (
                row["source"],
                row["category"],
                row["market"],
                row["source_event_id"],
            )
            record = EventRecord(
                family,
                _stored_event(row),
                tuple(log.get(key, ())) if row["source_event_id"] else (),
                row["release_clock"],
                row["provider_created_at"],
            )
            for symbol in linked:
                records[symbol].append(record)
    news = (
        await db.execute(
            _NEWS,
            {
                "market": _EVENT_MARKET[market],
                "symbols": sorted(symbol_of),
                "floor": floor,
                "ceiling": ceiling,
            },
        )
    ).mappings()
    return dict(records), news_inputs(list(news), symbol_of)


async def load_partitions(
    db: AsyncSession, market: str, start: date, end: date
) -> list[dict[str, Any]]:
    parts = [
        part
        for (m, _family), items in r.COVERAGE_PARTITIONS.items()
        if m == market
        for part in items
    ]
    if not parts:
        return []
    rows = (
        await db.execute(
            _PARTITIONS,
            {
                "sources": [p[0] for p in parts],
                "categories": [p[1] for p in parts],
                "markets": [p[2] for p in parts],
                "start_day": start,
                "end_day": end,
            },
        )
    ).mappings()
    return [{**row, "finished_at": _aware(row["finished_at"])} for row in rows]


def proven_families(
    market: str,
    partitions: Sequence[Mapping[str, Any]],
    decision: datetime,
    window_start: datetime,
) -> set[str]:
    proven = set()
    first, last = local_day(market, window_start), local_day(market, decision)
    days = [first + timedelta(days=i) for i in range((last - first).days + 1)]
    for (m, family), parts in r.COVERAGE_PARTITIONS.items():
        if m != market:
            continue
        if all(
            r.coverage_proven(
                [
                    p
                    for p in partitions
                    if (p["source"], p["category"], p["market"]) == part
                ],
                days=days,
                decision=decision,
            )
            for part in parts
        ):
            proven.add(family)
    return proven


@dataclass(frozen=True)
class AccountState:
    held: Mapping[str, Decimal]  # confirmed quantity per symbol
    holdings_state: str  # confirmed | unconfirmed | stale | unavailable
    cash: Decimal | None


def account_state(
    market: str, rows: Sequence[Mapping[str, Any]], cutoff: datetime
) -> AccountState:
    prefixes = _ACCOUNT_PREFIXES[market]
    relevant = [row for row in rows if prefixes and row["account"].startswith(prefixes)]
    if not relevant:
        return AccountState({}, "unavailable", None)
    held: dict[str, Decimal] = {}
    for row in relevant:
        for holding in row["holdings"] or []:
            quantity = (
                _decimal(holding.get("quantity")) if isinstance(holding, dict) else None
            )
            if (
                quantity is not None
                and quantity > 0
                and _holding_market(row["account"], holding) == market
                and isinstance(holding.get("symbol"), str)
            ):
                symbol = holding["symbol"]
                held[symbol] = held.get(symbol, Decimal(0)) + quantity
    if any(_HOLDINGS_INCOMPLETE.intersection(row["reasons"] or []) for row in relevant):
        state = "unconfirmed"
    elif (
        cutoff - min(_aware(row["observed_at"]) for row in relevant)
        > r.HOLDINGS_STALE_AFTER
    ):
        state = "stale"
    else:
        state = "confirmed"
    currency = _CASH_CURRENCY.get(market)
    cash: Decimal | None = None
    if currency is not None:
        values = [_decimal((row["cash"] or {}).get(currency)) for row in relevant]
        cash = None if any(v is None for v in values) else sum(values, Decimal(0))
    return AccountState(held, state, cash)


async def load_account_state(
    db: AsyncSession, market: str, cutoff: datetime
) -> AccountState:
    rows = list((await db.execute(_ACCOUNTS, {"cutoff": cutoff})).mappings())
    return account_state(market, rows, cutoff)


# ---- build -----------------------------------------------------------------


@dataclass
class Comparison:
    trades: list[r.Trade] = field(default_factory=list)
    decisions: list[r.Decision] = field(default_factory=list)
    choices: dict[str, dict[str, r.ArmChoice]] = field(default_factory=dict)


def to_decision(
    stored: StoredDecision,
    inputs: Sequence[r.NonPriceInput],
    proven: set[str],
    account: AccountState,
) -> r.Decision:
    window_start = event_window_start(stored.market, stored.decision_at)
    events = r.summarize_inputs(
        [item for item in inputs if item.symbol == stored.symbol],
        market=stored.market,
        decision=stored.decision_at,
        window_start=window_start,
        proven_families=proven,
    )
    score, reason = r.price_score(stored.row, stored.weights)
    eligibility = None
    exclusion = stored.row.get("exclusion_reason")
    if exclusion:
        eligibility = f"excluded:{exclusion}"
    elif stored.side == "sell":
        if account.holdings_state != "confirmed":
            eligibility = f"holdings_{account.holdings_state}"
        elif stored.symbol not in account.held:
            eligibility = "not_held"
    return r.Decision(
        source=stored.source,
        group=stored.group,
        decision_key=stored.key,
        market=stored.market,
        session=stored.session,
        side=stored.side,
        symbol=stored.symbol,
        decision_at=stored.decision_at,
        score=score,
        score_reason=reason,
        eligibility_reason=eligibility,
        events=events,
        stored_score=None if stored.stored_score is None else str(stored.stored_score),
        row_kind="add_on"
        if stored.side == "buy" and stored.row.get("row_kind") == "add_on"
        else None,
    )


async def compare(
    db: AsyncSession,
    stored: Sequence[StoredDecision],
    quotes: QuoteSource,
    *,
    as_of: datetime,
) -> Comparison:
    if not stored:
        return Comparison()
    market = stored[0].market
    decision_times = sorted({item.decision_at for item in stored})
    floor = min(event_window_start(market, t) for t in decision_times)
    records, news = await load_inputs(
        db, market, {item.symbol for item in stored}, floor, max(decision_times)
    )
    news_by_symbol: dict[str, list[r.NonPriceInput]] = defaultdict(list)
    for item in news:
        news_by_symbol[item.symbol].append(item)
    partitions = await load_partitions(
        db, market, local_day(market, floor), local_day(market, max(decision_times))
    )
    accounts = {t: await load_account_state(db, market, t) for t in decision_times}
    grouped: dict[str, list[r.Decision]] = defaultdict(list)
    result = Comparison()
    for item in stored:
        proven = proven_families(
            market,
            partitions,
            item.decision_at,
            event_window_start(market, item.decision_at),
        )
        events = [
            found
            for record in records.get(item.symbol, [])
            if (
                found := event_input_at(
                    record,
                    market=market,
                    symbol=item.symbol,
                    decision=item.decision_at,
                )
            )
            is not None
        ]
        decision = to_decision(
            item,
            [*events, *news_by_symbol.get(item.symbol, [])],
            proven,
            accounts[item.decision_at],
        )
        grouped[decision.group].append(decision)
        result.decisions.append(decision)
    entry_field = {"buy": "ask", "sell": "bid"}
    for group in grouped.values():
        choices = r.select_arms(group)
        result.choices.update(choices)
        for decision in group:
            arms = [
                arm
                for arm, choice in choices[decision.decision_key].items()
                if choice.entered
            ]
            if not arms:
                continue
            account = accounts[decision.decision_at]
            access = r.AccessFacts(
                cash=account.cash,
                held_quantity=account.held.get(decision.symbol)
                if decision.side == "sell"
                else None,
            )
            needs_quote = decision.session in r.SUPPORTED_SESSIONS[
                decision.market
            ] and not (
                decision.side == "buy" and access.cash is not None and access.cash <= 0
            )
            lookup = (
                await quotes.next_quote(
                    decision.symbol, entry_field[decision.side], decision.decision_at
                )
                if needs_quote
                else None
            )
            entry = r.enter(decision, access, lookup)
            for horizon in horizons_for(decision.source, decision.market):
                if entry.outcome != r.OUT_FILLED:
                    closed = r.HorizonResult(horizon, entry.outcome, entry.reason, None)
                else:
                    exit_at, reason = exit_time(
                        decision.source, decision.market, decision.decision_at, horizon
                    )
                    exit_lookup = (
                        await quotes.next_quote(decision.symbol, "bid", exit_at)
                        if exit_at is not None and exit_at + r.QUOTE_MAX_DELAY <= as_of
                        else None
                    )
                    closed = r.close_horizon(
                        decision,
                        entry,
                        horizon,
                        exit_at=exit_at,
                        exit_reason=reason,
                        lookup=exit_lookup,
                        as_of=as_of,
                    )
                for arm in arms:
                    result.trades.append(r.Trade(decision, arm, entry, closed))
    return result


def report(
    comparison: Comparison,
    *,
    market: str,
    start: datetime,
    end: datetime,
    as_of: datetime,
    sources: Sequence[str],
    quote_source: str,
    include_trades: bool,
    coverage: Mapping[str, SourceCoverage] | None = None,
) -> dict[str, Any]:
    states: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for decision in comparison.decisions:
        states[decision.source][decision.events.state] += 1
    body: dict[str, Any] = {
        "strategy_version": r.STRATEGY_VERSION,
        "rule_sha256": r.RULE_SHA256,
        "rules": r.rules(),
        "as_of": as_of.isoformat(),
        "market": market,
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "sources": list(sources),
        "quote_source": quote_source,
        "decisions": len(comparison.decisions),
        # A capped read ends at a whole decision group; effective_end is
        # exclusive and equals the requested end when nothing was cut.
        "coverage": {k: v.as_dict() for k, v in sorted((coverage or {}).items())},
        "truncated": any(v.truncated for v in (coverage or {}).values()),
        "event_states": {k: dict(sorted(v.items())) for k, v in sorted(states.items())},
        "groups": r.summarize(comparison.trades),
        "notes": [
            "Stored scores are read only; the price score is derived for this report.",
            "Fills need a next quote with size; no quote is fill_unknown, not a loss.",
            "losses_avoided and gains_missed compare each arm with arm A's measured trades it skipped.",
            "Sell trades value selling a confirmed holding now against holding to the exit.",
        ],
    }
    if include_trades:
        body["decision_rows"] = [
            {
                "key": d.decision_key,
                "source": d.source,
                "side": d.side,
                **({"row_kind": d.row_kind} if d.row_kind else {}),
                "symbol": d.symbol,
                "decision_at": d.decision_at.isoformat(),
                "session": d.session,
                "stored_score": d.stored_score,
                "price_score": None if d.score is None else str(d.score),
                "price_score_reason": d.score_reason,
                "eligibility_reason": d.eligibility_reason,
                "events": d.events.as_dict(),
                "arms": {
                    arm: {"entered": c.entered, "reason": c.reason}
                    for arm, c in comparison.choices.get(d.decision_key, {}).items()
                },
            }
            for d in comparison.decisions
        ]
        body["trades"] = [
            {
                "key": t.decision.decision_key,
                "arm": t.arm,
                "horizon": t.horizon.horizon,
                "entry_outcome": t.entry.outcome,
                "entry_reason": t.entry.reason,
                "entry_quote": None
                if t.entry.quote is None
                else t.entry.quote.evidence(),
                "entry_price": None if t.entry.price is None else str(t.entry.price),
                "quantity": None if t.entry.quantity is None else str(t.entry.quantity),
                "horizon_outcome": t.horizon.outcome,
                "horizon_reason": t.horizon.reason,
                "exit_at": None
                if t.horizon.exit_at is None
                else t.horizon.exit_at.isoformat(),
                "exit_quote": None
                if t.horizon.exit_quote is None
                else t.horizon.exit_quote.evidence(),
                "exit_price": None
                if t.horizon.exit_price is None
                else str(t.horizon.exit_price),
                "net_pnl": None
                if t.horizon.net_pnl is None
                else str(t.horizon.net_pnl),
            }
            for t in comparison.trades
        ]
    return body
