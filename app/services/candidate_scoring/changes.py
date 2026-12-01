"""Find stored input changes for the latest candidate scoring universe."""

from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.candidate_scoring.policy import Market
from app.services.candidate_scoring.ranking import BOARDS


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
        SELECT DISTINCT symbol FROM {table}
        WHERE symbol IN :symbols AND retrieved_at >= :since AND retrieved_at < :cutoff
    """,
    )


_CRYPTO = Source(
    "public.crypto_candles_1m",
    """
    SELECT DISTINCT i.venue_symbol
    FROM public.crypto_instruments i
    JOIN public.crypto_candles_1m c ON c.instrument_id = i.id
    WHERE i.venue_symbol IN :symbols AND i.venue = :market AND i.product = :product
      AND i.quote_asset = :quote_asset
      AND c.ingested_at >= :since AND c.ingested_at < :cutoff
""",
)
_EVENTS = Source(
    "public.market_events",
    """
    SELECT DISTINCT affected.symbol
    FROM public.market_events e
    CROSS JOIN LATERAL unnest(array_prepend(e.symbol, e.symbols)) AS affected(symbol)
    WHERE e.market = :event_market AND affected.symbol IN :symbols
      AND e.first_received_at >= :since AND e.first_received_at < :cutoff
""",
)
_REVISIONS = Source(
    "public.market_event_revisions",
    """
    SELECT DISTINCT affected.symbol
    FROM public.market_events e
    JOIN public.market_event_revisions r
      ON (r.source, r.category, r.market, r.source_event_id) =
         (e.source, e.category, e.market, e.source_event_id)
    CROSS JOIN LATERAL unnest(array_prepend(e.symbol, e.symbols)) AS affected(symbol)
    WHERE e.market = :event_market AND affected.symbol IN :symbols
      AND r.observed_at >= :since AND r.observed_at < :cutoff
""",
)
_NEWS = Source(
    "public.symbol_news_relevance",
    """
    SELECT DISTINCT symbol FROM public.symbol_news_relevance
    WHERE market = :event_market AND symbol IN :symbols
      AND updated_at >= :naive_since AND updated_at < :naive_cutoff
""",
)
_RSI = Source(
    "research.kr_rsi_5m",
    """
    SELECT DISTINCT symbol FROM research.kr_rsi_5m
    WHERE symbol IN :symbols AND stored_at >= :since AND stored_at < :cutoff
""",
    ("research.kr_rsi_5m",),
)
_TOSS_INVESTOR = Source(
    "research.toss_investor_ranking_snapshots",
    """
    SELECT DISTINCT r.symbol
    FROM research.toss_investor_ranking_snapshots s
    JOIN research.toss_investor_ranking_rows r ON r.snapshot_id = s.id
    WHERE r.symbol IN :symbols AND s.first_received_at >= :since
      AND s.first_received_at < :cutoff
""",
    ("research.toss_investor_ranking_snapshots", "research.toss_investor_ranking_rows"),
)
_TOSS_SECTOR = Source(
    "research.toss_sector_ranking_snapshots",
    """
    SELECT DISTINCT m.symbol
    FROM research.toss_sector_ranking_snapshots s
    JOIN research.toss_sector_ranking_rows r ON r.snapshot_id = s.id
    JOIN research.toss_sector_members m ON m.sector_id = r.sector_id
    WHERE s.market = :toss_market AND m.symbol IN :symbols
      AND s.first_received_at >= :since AND s.first_received_at < :cutoff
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
    "kr": (_minutes("kr"), _RSI, _TOSS_INVESTOR, _TOSS_SECTOR),
    "us": (_minutes("us"), _TOSS_SECTOR),
    "upbit": (_CRYPTO,),
    "binance": (_CRYPTO,),
}
_CRYPTO_ALIASES = text("""
    SELECT venue_symbol, base_asset FROM public.crypto_instruments
    WHERE venue_symbol IN :symbols AND venue = :market AND product = :product
      AND quote_asset = :quote_asset
""").bindparams(bindparam("symbols", expanding=True))
_RELATION = text("SELECT to_regclass(:name) IS NOT NULL")


async def detect_changes(
    db: AsyncSession, market: Market, base: dict, cutoff: datetime
) -> dict | None:
    """Coalesce by source and symbol, with no cursor beyond the saved cutoff."""
    from app.services.candidate_scoring.inputs import read_watchlist

    symbols = {row["symbol"] for board in BOARDS for row in base.get(board) or ()}
    symbols.update(row["symbol"] for row in await read_watchlist(db, market, cutoff))
    if not symbols:
        return None

    since = datetime.fromisoformat(base["cutoff_at"])
    params = {
        "symbols": sorted(symbols),
        # Snapshots exclude observations exactly at their cutoff, so include
        # the lower boundary here. The new cutoff is likewise exclusive.
        "since": since,
        "cutoff": cutoff,
        "naive_since": since.astimezone(UTC).replace(tzinfo=None),
        "naive_cutoff": cutoff.astimezone(UTC).replace(tzinfo=None),
        "market": market,
        "event_market": "crypto" if market in ("upbit", "binance") else market,
        "toss_market": market.upper(),
        "product": "usdm_futures" if market == "binance" else "spot",
        "quote_asset": "USDT" if market == "binance" else "KRW",
    }
    changed_symbols: set[str] = set()
    changed_sources: list[str] = []
    aliases: dict[str, set[str]] = defaultdict(set)
    for symbol in symbols:
        aliases[symbol].add(symbol)
    if market in ("upbit", "binance"):
        for symbol, asset in await db.execute(_CRYPTO_ALIASES, params):
            aliases[asset].add(symbol)
    event_params = {**params, "symbols": sorted(aliases)}
    for source in (*_MARKET_SOURCES[market], _EVENTS, _REVISIONS, _NEWS):
        for table in source.optional_tables:
            if not await db.scalar(_RELATION, {"name": table}):
                break
        else:
            statement = text(source.query).bindparams(
                bindparam("symbols", expanding=True)
            )
            event_source = source in (_EVENTS, _REVISIONS, _NEWS)
            hits = (
                await db.scalars(statement, event_params if event_source else params)
            ).all()
            if hits:
                changed_sources.append(source.name)
                for hit in hits:
                    changed_symbols.update(aliases[hit] if event_source else (hit,))
    if not changed_symbols:
        return None
    return {
        "kind": "change",
        "sources": sorted(changed_sources),
        "symbols": len(changed_symbols),
        "base_run_id": base["run_id"],
    }
