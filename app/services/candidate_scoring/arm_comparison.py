"""hk 7590: read stored scores and evidence, build the A/B/C arm comparison.

Read-only. Every statement is a SELECT (scoring runs, the early-detection
journal, market events, news links, account snapshots, stored Upbit books) or a
Redis XRANGE on ``quotes:toss``; the caller owns a READ ONLY transaction. Stored
scores and journal rows are never written. The rules live in ``arm_rules``.
"""

from __future__ import annotations

import re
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
from app.services.us_premarket_forward.rules import benzinga_release_instant

ZONES = {"kr": "Asia/Seoul", "us": "America/New_York"}
STREAM_KEY = "quotes:toss"
STREAM_SCAN_LIMIT = 5000
STREAM_SESSION = {"kr": "krx_regular", "us": "us_regular"}
UPBIT_BANDS_BP = (10, 25)
_TIMED_RECEIPT = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}")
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
    SELECT e.id, e.source, e.category, e.symbol, e.source_event_id, e.event_date,
           e.published_at, e.published_precision, e.provider_created_at,
           e.raw_payload_json->>'rcept_dt' AS rcept_dt,
           e.raw_payload_json->>'time' AS release_clock,
           e.first_received_at, e.revised_at,
           (SELECT max(v.observed_at) FROM public.market_event_revisions v
             WHERE v.source = e.source AND v.category = e.category
               AND v.market = e.market AND v.source_event_id = e.source_event_id
           ) AS last_revision_at
    FROM public.market_events e
    WHERE e.market = :market AND e.symbol IN :symbols
      AND e.source IN :sources AND e.category IN :categories
      AND e.event_date BETWEEN :start_day AND :end_day
""").bindparams(
    bindparam("symbols", expanding=True),
    bindparam("sources", expanding=True),
    bindparam("categories", expanding=True),
)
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
            received = datetime.fromtimestamp(
                int(entry_id.split("-", 1)[0]) / 1000, UTC
            )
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
                price,
                None if size is None else size * price,
                tick.ts,
                received,
                f"{STREAM_KEY}:{entry_id}",
            )
        )
    return r.QuoteLookup(None, "quote_scan_truncated" if truncated else "no_quote")


class TossStreamQuotes:
    """Next quotes from ``quotes:toss`` (read-only XRANGE, no consumer group)."""

    def __init__(self, redis: Any, market: str) -> None:
        self.redis = redis
        self.market = market
        self._oldest: datetime | None | bool = False

    async def _oldest_at(self) -> datetime | None:
        if self._oldest is False:
            head = await self.redis.xrange(STREAM_KEY, "-", "+", count=1)
            self._oldest = (
                datetime.fromtimestamp(int(head[0][0].split("-", 1)[0]) / 1000, UTC)
                if head
                else None
            )
        return self._oldest  # type: ignore[return-value]

    async def next_quote(
        self, symbol: str, side_field: str, at: datetime
    ) -> r.QuoteLookup:
        oldest = await self._oldest_at()
        if oldest is None or oldest > at:
            return r.QuoteLookup(None, "quote_history_unavailable")
        start = int(at.timestamp() * 1000)
        end = int((at + r.QUOTE_MAX_DELAY).timestamp() * 1000)
        entries = await self.redis.xrange(
            STREAM_KEY, str(start), str(end), count=STREAM_SCAN_LIMIT
        )
        return first_stream_quote(
            entries,
            market=self.market,
            symbol=symbol,
            side_field=side_field,
            at=at,
            truncated=len(entries) >= STREAM_SCAN_LIMIT,
        )


def upbit_band_quote(
    row: Mapping[str, Any], side_field: str, notional: Decimal
) -> r.QuoteLookup:
    """Conservative quote from a stored Upbit book.

    The stored book keeps the KRW depth inside 10 and 25 bp of the mid, not
    the best-level size, so the fill price is the band edge of the narrowest
    band whose depth covers the notional (the wider band when none does).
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
    chosen: tuple[int, Decimal] | None = None
    for band in UPBIT_BANDS_BP:
        value = (
            _decimal(depth.get(f"{prefix}_{band}bp"))
            if isinstance(depth, Mapping)
            else None
        )
        if value is None:
            continue
        chosen = (band, value)
        if value >= notional:
            break
    if chosen is None:
        return r.QuoteLookup(
            r.Quote(
                ask if prefix == "ask" else bid,
                None,
                event_at,
                received,
                "upbit_exec_candidate_rows",
            )
        )
    band, available = chosen
    shift = Decimal(band) / Decimal(10_000)
    price = mid * (1 + shift) if prefix == "ask" else mid * (1 - shift)
    return r.QuoteLookup(
        r.Quote(
            price, available, event_at, received, f"upbit_exec_candidate_rows:{band}bp"
        )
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
        return upbit_band_quote(row, side_field, r.NOTIONAL["upbit"])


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
            out.append(
                StoredDecision(
                    r.SOURCE_RUN,
                    f"run:{run['id']}:{side}",
                    f"run:{run['id']}:{side}:{row['symbol']}",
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


async def load_decisions(
    db: AsyncSession,
    market: str,
    start: datetime,
    end: datetime,
    sources: Sequence[str],
    limit: int,
) -> list[StoredDecision]:
    out: list[StoredDecision] = []
    params = {"market": market, "start": start, "end": end, "limit": limit}
    if r.SOURCE_RUN in sources:
        for run in (await db.execute(_RUNS, params)).mappings():
            out.extend(decisions_from_run(run))
    if r.SOURCE_DETECTION in sources:
        for row in (await db.execute(_DETECTIONS, params)).mappings():
            out.append(decision_from_detection(row, market))
    return out


def _event_published(row: Mapping[str, Any]) -> tuple[datetime | None, tuple | None]:
    if row["source"] == "benzinga" and row["category"] == "earnings":
        return benzinga_release_instant(
            row["event_date"], row.get("release_clock")
        ), None
    published = _aware(row.get("published_at"))
    if published is not None and row.get("published_precision") in _EXACT_PRECISION:
        return published, None
    receipt = row.get("rcept_dt")
    if (
        row["source"] == "dart"
        and isinstance(receipt, str)
        and _TIMED_RECEIPT.match(receipt)
    ):
        try:
            parsed = datetime.fromisoformat(receipt)
        except ValueError:
            parsed = None
        if parsed is not None:
            zone = ZoneInfo("Asia/Seoul")
            return (
                parsed.replace(tzinfo=zone) if parsed.tzinfo is None else parsed
            ).astimezone(UTC), None
    created = _aware(row.get("provider_created_at"))
    if created is not None:
        return created, None
    day = row.get("event_date")
    if isinstance(day, date):
        zone = ZoneInfo(ZONES.get(row.get("market_key", ""), "UTC"))
        lo = datetime.combine(day, time.min, zone).astimezone(UTC)
        return None, (lo, lo + timedelta(days=1))
    return None, None


def event_inputs(
    market: str, rows: Sequence[Mapping[str, Any]], symbol_of: Mapping[str, str]
) -> list[r.NonPriceInput]:
    families = _EVENT_SOURCES[market]
    out = []
    for row in rows:
        family = families.get((row["source"], row["category"]))
        symbol = symbol_of.get(row["symbol"])
        if family is None or symbol is None:
            continue
        published, bounds = _event_published({**row, "market_key": market})
        revisions = [
            v
            for v in (
                _aware(row.get("revised_at")),
                _aware(row.get("last_revision_at")),
            )
            if v
        ]
        out.append(
            r.NonPriceInput(
                family=family,
                source=row["source"],
                source_id=str(
                    row.get("source_event_id") or f"market_events:{row['id']}"
                ),
                symbol=symbol,
                published_at=published,
                first_received_at=_aware(row.get("first_received_at")),
                revised_at=max(revisions) if revisions else None,
                relevance="direct",
                published_range=bounds,
            )
        )
    return out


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


async def load_inputs(
    db: AsyncSession,
    market: str,
    symbols: set[str],
    floor: datetime,
    ceiling: datetime,
) -> list[r.NonPriceInput]:
    if not symbols:
        return []
    symbol_of = {v: s for s in symbols for v in symbol_variants(market, s)}
    out: list[r.NonPriceInput] = []
    families = _EVENT_SOURCES[market]
    if families:
        rows = (
            await db.execute(
                _EVENTS,
                {
                    "market": _EVENT_MARKET[market],
                    "symbols": sorted(symbol_of),
                    "sources": sorted({s for s, _ in families}),
                    "categories": sorted({c for _, c in families}),
                    "start_day": floor.date() - timedelta(days=1),
                    "end_day": ceiling.date() + timedelta(days=1),
                },
            )
        ).mappings()
        out.extend(event_inputs(market, list(rows), symbol_of))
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
    out.extend(news_inputs(list(news), symbol_of))
    return out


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
    held: frozenset[str]
    holdings_state: str  # confirmed | unconfirmed | stale | unavailable
    cash: Decimal | None


def account_state(
    market: str, rows: Sequence[Mapping[str, Any]], cutoff: datetime
) -> AccountState:
    prefixes = _ACCOUNT_PREFIXES[market]
    relevant = [row for row in rows if prefixes and row["account"].startswith(prefixes)]
    if not relevant:
        return AccountState(frozenset(), "unavailable", None)
    held: set[str] = set()
    for row in relevant:
        for holding in row["holdings"] or []:
            if (
                isinstance(holding, dict)
                and _holding_market(row["account"], holding) == market
                and isinstance(holding.get("symbol"), str)
                and (_decimal(holding.get("quantity")) or 0) > 0
            ):
                held.add(holding["symbol"])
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
    return AccountState(frozenset(held), state, cash)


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
    inputs = await load_inputs(
        db, market, {item.symbol for item in stored}, floor, max(decision_times)
    )
    by_symbol: dict[str, list[r.NonPriceInput]] = defaultdict(list)
    for item in inputs:
        by_symbol[item.symbol].append(item)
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
        decision = to_decision(
            item, by_symbol.get(item.symbol, []), proven, accounts[item.decision_at]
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
            access = r.AccessFacts(cash=accounts[decision.decision_at].cash)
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
                "quantity": None if t.entry.quantity is None else str(t.entry.quantity),
                "horizon_outcome": t.horizon.outcome,
                "horizon_reason": t.horizon.reason,
                "exit_at": None
                if t.horizon.exit_at is None
                else t.horizon.exit_at.isoformat(),
                "exit_quote": None
                if t.horizon.exit_quote is None
                else t.horizon.exit_quote.evidence(),
                "net_pnl": None
                if t.horizon.net_pnl is None
                else str(t.horizon.net_pnl),
            }
            for t in comparison.trades
        ]
    return body
