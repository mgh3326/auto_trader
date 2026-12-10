"""Market event taxonomy: categories, markets, statuses, time hints (ROB-128).

Single source of truth for enum-like sets used by ingestion, query, and router code.
"""

from __future__ import annotations

CATEGORIES: frozenset[str] = frozenset(
    {
        "earnings",
        "economic",
        "disclosure",
        "crypto_exchange_notice",
        "crypto_protocol",
        "tokenomics",
        "regulatory",
        # ROB-408: 비실적 촉매 카테고리
        "conference",
        "corporate_event",
        "product_launch",
        "policy_regulation",
        "lockup_expiry",
        "index_rebalance",
        # hk 6513: Benzinga calendar 확장 (추가형 — 기존 값 불변)
        "analyst_rating",
        "guidance",
        "dividend",
        "short_interest",
        "wiim",
        # hk 6659: additional Benzinga calendar and signal evidence.
        "split",
        "merger_acquisition",
        "offering",
        "fda",
        "ipo",
        "option_activity",
        "insider_trade",
        "congress_trade",
        "analyst_insight",
        "breaking_news",
        # hk 7188: one news item with the price reaction measured around it
        # (Benzinga NewsQuantified). Retired in hk 8657: the collector and its rows
        # are gone; the name stays so the opt-in exclusion below keeps hiding it.
        "news_reaction",
        # hk 7920: Benzinga earnings-call transcript summaries
        # (GET /api/v1/transcripts/summaries). Named for what the row holds;
        # the sentiment value rides along as a market_event_values row.
        "call_summary",
    }
)

#: Categories a market_events reader returns only when asked for by name
#: (hk 7188): their volume would swamp a category-less read or exceed its row
#: and bind-parameter limits.
OPT_IN_CATEGORIES: frozenset[str] = frozenset({"news_reaction"})

MARKETS: frozenset[str] = frozenset({"us", "kr", "crypto", "global"})

STATUSES: frozenset[str] = frozenset(
    {"scheduled", "released", "revised", "cancelled", "tentative"}
)

TIME_HINTS: frozenset[str] = frozenset(
    {"before_open", "after_close", "during_market", "unknown"}
)

PARTITION_STATUSES: frozenset[str] = frozenset(
    {"pending", "running", "succeeded", "failed", "partial"}
)

SOURCES: frozenset[str] = frozenset(
    {
        "finnhub",
        "dart",
        "naver_disclosure",
        "upbit",
        "bithumb",
        "binance",
        "token_unlocks",
        "forexfactory",
        "wisefn",
        "tradingview",
        # hk 7202: tvscreener economic calendar (actual/forecast/previous).
        # Not a retired triple: see MARKET_EVENT_RETIRED_TRIPLES.
        "tradingview_calendar",
        "benzinga",
        "benzinga_pro",
        "kis_ksd",
        # hk 6407: SEC EDGAR official disclosures (manual collector, no schedule)
        "sec",
        "upbit_notice",
        "bithumb_notice",
    }
)


def validate_category(category: str) -> None:
    if category not in CATEGORIES:
        raise ValueError(f"unknown category: {category!r}")


def validate_market(market: str) -> None:
    if market not in MARKETS:
        raise ValueError(f"unknown market: {market!r}")


def validate_partition_status(status: str) -> None:
    if status not in PARTITION_STATUSES:
        raise ValueError(f"unknown partition status: {status!r}")
