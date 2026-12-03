"""Find stored input changes for the latest candidate scoring universe."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.symbol import to_kis_symbol, to_yahoo_symbol
from app.services.candidate_scoring.policy import Market
from app.services.candidate_scoring.ranking import BOARDS
from app.services.collection_usage import record_collection_reader_hits


@dataclass(frozen=True)
class Source:
    name: str
    query: str
    optional_tables: tuple[str, ...] = ()


def _minutes(market: Market) -> Source:
    table = f"research.{market}_candles_1m"
    return Source(
        table,
        f"""
        SELECT symbol, retrieved_at AS received_at FROM {table}
        WHERE symbol IN :symbols AND retrieved_at >= :floor AND retrieved_at < :cutoff
    """,
    )


_CRYPTO = Source(
    "public.crypto_candles_1m",
    """
    SELECT i.venue_symbol AS symbol, c.ingested_at AS received_at
    FROM public.crypto_instruments i
    JOIN public.crypto_candles_1m c ON c.instrument_id = i.id
    WHERE i.venue_symbol IN :symbols AND i.venue = :market AND i.product = :product
      AND i.quote_asset = :quote_asset
      AND c.ingested_at >= :floor AND c.ingested_at < :cutoff
""",
)
_EVENTS = Source(
    "public.market_events",
    """
    SELECT affected.symbol, e.first_received_at AS received_at
    FROM public.market_events e
    CROSS JOIN LATERAL (SELECT e.symbol AS symbol UNION SELECT unnest(e.symbols)) affected
    WHERE e.market = :event_market AND affected.symbol IN :symbols
      AND e.first_received_at >= :floor AND e.first_received_at < :cutoff
""",
)
_REVISIONS = Source(
    "public.market_event_revisions",
    """
    SELECT affected.symbol, r.observed_at AS received_at
    FROM public.market_events e
    JOIN public.market_event_revisions r
      ON (r.source, r.category, r.market, r.source_event_id) =
         (e.source, e.category, e.market, e.source_event_id)
    LEFT JOIN LATERAL (
        SELECT p.raw_payload_json
        FROM public.market_event_revisions p
        WHERE (p.source, p.category, p.market, p.source_event_id) =
              (r.source, r.category, r.market, r.source_event_id)
          AND p.revision_seq < r.revision_seq
        ORDER BY p.revision_seq DESC LIMIT 1
    ) previous ON true
    CROSS JOIN LATERAL (
        SELECT e.symbol AS symbol
        UNION SELECT unnest(e.symbols)
        UNION SELECT upper(btrim(r.raw_payload_json->>'ticker')) WHERE r.source = 'benzinga'
        UNION SELECT upper(btrim(r.raw_payload_json->>'symbol')) WHERE r.source = 'benzinga'
        UNION SELECT upper(btrim(previous.raw_payload_json->>'ticker')) WHERE r.source = 'benzinga'
        UNION SELECT upper(btrim(previous.raw_payload_json->>'symbol')) WHERE r.source = 'benzinga'
    ) affected
    WHERE e.market = :event_market AND affected.symbol IN :symbols
      AND r.observed_at >= :floor AND r.observed_at < :cutoff
""",
)
_KR_AUCTION = Source(
    "research.kr_auction_minute_revisions",
    """
    SELECT symbol, revised_at AS received_at FROM research.kr_auction_minute_revisions
    WHERE symbol IN :symbols AND revised_at >= :floor AND revised_at < :cutoff
""",
    ("research.kr_auction_minute_revisions",),
)
_NEWS = Source(
    "public.symbol_news_relevance",
    """
    SELECT symbol, updated_at AT TIME ZONE 'UTC' AS received_at
    FROM public.symbol_news_relevance
    WHERE market = :event_market AND symbol IN :symbols
      AND updated_at >= :naive_floor AND updated_at < :naive_cutoff
""",
)
_RSI = Source(
    "research.kr_rsi_5m",
    """
    SELECT symbol, stored_at AS received_at FROM research.kr_rsi_5m
    WHERE symbol IN :symbols AND stored_at >= :floor AND stored_at < :cutoff
""",
    ("research.kr_rsi_5m",),
)
_TOSS_INVESTOR = Source(
    "research.toss_investor_ranking_snapshots",
    """
    SELECT r.symbol, s.first_received_at AS received_at
    FROM research.toss_investor_ranking_snapshots s
    JOIN research.toss_investor_ranking_rows r ON r.snapshot_id = s.id
    WHERE r.symbol IN :symbols AND s.first_received_at >= :floor
      AND s.first_received_at < :cutoff
""",
    ("research.toss_investor_ranking_snapshots", "research.toss_investor_ranking_rows"),
)
_TOSS_SECTOR = Source(
    "research.toss_sector_ranking_snapshots",
    """
    SELECT m.symbol, s.first_received_at AS received_at
    FROM research.toss_sector_ranking_snapshots s
    JOIN research.toss_sector_ranking_rows r ON r.snapshot_id = s.id
    JOIN research.toss_sector_members m ON m.sector_id = r.sector_id
    WHERE s.market = :toss_market AND m.symbol IN :symbols
      AND s.first_received_at >= :floor AND s.first_received_at < :cutoff
      AND m.version_id = (
          SELECT id FROM research.toss_sector_tree_versions
          WHERE fetched_at < :cutoff ORDER BY fetched_at DESC, id DESC LIMIT 1
      )
""",
    (
        "research.toss_sector_ranking_snapshots",
        "research.toss_sector_ranking_rows",
        "research.toss_sector_members",
        "research.toss_sector_tree_versions",
    ),
)
_MARKET_SOURCES = {
    "kr": (_minutes("kr"), _KR_AUCTION, _RSI, _TOSS_INVESTOR, _TOSS_SECTOR),
    "us": (_minutes("us"), _TOSS_SECTOR),
    "upbit": (_CRYPTO,),
    "binance": (_CRYPTO,),
}
_READER_COLLECTIONS = {
    "research.toss_investor_ranking_snapshots": (
        "toss_investor_ranking_snapshots",
        "toss_investor_ranking_rows",
    ),
    "research.toss_sector_ranking_snapshots": (
        "toss_sector_ranking_snapshots",
        "toss_sector_ranking_rows",
        "toss_sector_members",
        "toss_sector_tree_versions",
    ),
}
_CRYPTO_ALIASES = text("""
    SELECT venue_symbol, base_asset FROM public.crypto_instruments
    WHERE venue_symbol IN :symbols AND venue = :market AND product = :product
      AND quote_asset = :quote_asset
""").bindparams(bindparam("symbols", expanding=True))
_RELATION = text("SELECT to_regclass(:name) IS NOT NULL")


# Keep late-commit detection bounded across restarts and scheduled runs. Preserve
# this duration with the digest format: changing it changes the compared window.
RECEIPT_OVERLAP = timedelta(minutes=30)
RECEIPT_FIELD = "_receipt_digests"


async def scan_receipts(
    db: AsyncSession,
    market: Market,
    symbols: set[str],
    floor: datetime,
    cutoff: datetime,
    since: datetime,
):
    if not symbols:
        return
    params = {
        "symbols": sorted(symbols),
        "floor": floor,
        "since": since,
        "cutoff": cutoff,
        "naive_floor": floor.astimezone(UTC).replace(tzinfo=None),
        "naive_cutoff": cutoff.astimezone(UTC).replace(tzinfo=None),
        "market": market,
        "event_market": "crypto" if market in ("upbit", "binance") else market,
        "toss_market": market.upper(),
        "product": "usdm_futures" if market == "binance" else "spot",
        "quote_asset": "USDT" if market == "binance" else "KRW",
    }
    aliases: dict[str, set[str]] = defaultdict(set)
    for symbol in symbols:
        aliases[symbol].add(symbol)
    if market in ("upbit", "binance"):
        for symbol, asset in await db.execute(_CRYPTO_ALIASES, params):
            aliases[asset].add(symbol)
    event_params = {**params, "symbols": sorted(aliases)}
    revision_aliases = {key: set(value) for key, value in aliases.items()}
    if market == "us":
        for symbol in symbols:
            for alias in (to_yahoo_symbol(symbol), to_kis_symbol(symbol)):
                revision_aliases.setdefault(alias, set()).add(symbol)

    for source in (*_MARKET_SOURCES[market], _EVENTS, _REVISIONS, _NEWS):
        for table in source.optional_tables:
            if not await db.scalar(_RELATION, {"name": table}):
                break
        else:
            source_aliases = revision_aliases if source == _REVISIONS else aliases
            query_params = (
                {**event_params, "symbols": sorted(source_aliases)}
                if source in (_EVENTS, _REVISIONS, _NEWS)
                else params
            )
            # Hash receipt multisets instead of retaining one record per bar.
            # Epoch values make the digest independent of session timezone.
            statement = text(f"""
                SELECT symbol,
                       max(received_at) AS last_received_at,
                       bool_or(received_at >= :since) AS new_receipt,
                       md5(string_agg(extract(epoch FROM received_at)::text, ','
                           ORDER BY received_at) FILTER (WHERE received_at < :since)) AS prior_digest
                FROM ({source.query}) receipts
                GROUP BY symbol
            """).bindparams(bindparam("symbols", expanding=True))
            collections = _READER_COLLECTIONS.get(source.name, ())
            rows = (await db.execute(statement, query_params)).mappings()
            if collections:
                await record_collection_reader_hits(*collections)
            yield source.name, source_aliases, rows


async def tracked_symbols(
    db: AsyncSession, market: Market, symbols: set[str], cutoff: datetime
) -> set[str]:
    from app.services.candidate_scoring.inputs import read_watchlist

    return symbols | {row["symbol"] for row in await read_watchlist(db, market, cutoff)}


async def receipt_digests(
    db: AsyncSession, market: Market, symbols: set[str], cutoff: datetime
) -> dict:
    """Per-source digests of the receipts before ``cutoff`` (the change baseline).

    ``last_received_at`` is the newest receipt seen in that same window across
    every source and tracked symbol (ISO text), or ``None`` when nothing arrived
    in it. It is the run's input-freshness evidence, not a change signal.
    """
    symbols = await tracked_symbols(db, market, symbols, cutoff)
    sources: dict[str, dict] = {}
    last_received: datetime | None = None
    async for name, _, rows in scan_receipts(
        db, market, symbols, cutoff - RECEIPT_OVERLAP, cutoff, cutoff
    ):
        sources[name] = {}
        for row in rows:
            sources[name][row["symbol"]] = row["prior_digest"]
            newest = row.get("last_received_at")
            if newest is not None and (last_received is None or newest > last_received):
                last_received = newest
    return {
        "tracked": sorted(symbols),
        "sources": sources,
        "last_received_at": last_received.isoformat()
        if last_received is not None
        else None,
    }


async def detect_changes(
    db: AsyncSession, market: Market, base: dict, cutoff: datetime
) -> dict | None:
    """Use the run cutoff and, when recorded, compare the preceding overlap."""
    symbols = await tracked_symbols(
        db,
        market,
        {row["symbol"] for board in BOARDS for row in base.get(board) or ()},
        cutoff,
    )
    since = datetime.fromisoformat(base["cutoff_at"])
    previous = base.get(RECEIPT_FIELD)
    floor = since - RECEIPT_OVERLAP if previous is not None else since
    previously_tracked = set(previous["tracked"]) if previous is not None else set()
    previous_sources = previous["sources"] if previous is not None else {}
    changed_symbols: set[str] = set()
    changed_sources: list[str] = []
    async for name, aliases, rows in scan_receipts(
        db, market, symbols, floor, cutoff, since
    ):
        old = previous_sources.get(name, {})
        hits: set[str] = set()
        for row in rows:
            symbol = row["symbol"]
            affected = aliases[symbol]
            if row["new_receipt"]:
                hits.update(affected)
            elif row["prior_digest"] != old.get(symbol):
                hits.update(affected & previously_tracked)
        if hits:
            changed_symbols.update(hits)
            changed_sources.append(name)
    if not changed_symbols:
        return None
    return {
        "kind": "change",
        "sources": sorted(changed_sources),
        "symbols": len(changed_symbols),
        "base_run_id": base["run_id"],
    }
