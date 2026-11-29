from __future__ import annotations

from types import SimpleNamespace

import pytest


def _article(
    title: str,
    *,
    market: str,
    summary: str | None = None,
    source: str = "Test Source",
    feed_source: str = "rss_test",
    stock_symbol: str | None = None,
    keywords: list[str] | None = None,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=None,
        title=title,
        url="https://example.com/article",
        source=source,
        feed_source=feed_source,
        market=market,
        summary=summary,
        article_published_at=None,
        keywords=keywords or [],
        stock_symbol=stock_symbol,
        stock_name=None,
    )


@pytest.mark.unit
def test_format_us_news_groups_macro_big_tech_earnings_and_noise():
    from app.services.market_news_briefing_formatter import format_market_news_briefing

    macro = _article(
        "Fed rate cut hopes lift S&P 500 futures before CPI report",
        market="us",
        summary="Inflation data and Treasury yields remain the macro focus.",
    )
    big_tech = _article(
        "Microsoft and Nvidia lead Nasdaq as AI chip demand grows",
        market="us",
        summary="Big tech and semiconductors continue to drive market sentiment.",
        stock_symbol="NVDA",
    )
    earnings = _article(
        "Apple earnings beat estimates but guidance disappoints",
        market="us",
        summary="Quarterly results and outlook are in focus.",
        stock_symbol="AAPL",
    )
    lifestyle = _article(
        "Celebrity mansion sells after renovation show",
        market="us",
        summary="Real estate lifestyle story with no market signal.",
    )

    briefing = format_market_news_briefing(
        [lifestyle, earnings, big_tech, macro], market="us", limit=10
    )

    assert briefing.market == "us"
    assert briefing.summary["included"] == 3
    assert briefing.summary["excluded"] == 1
    section_ids = [section.section_id for section in briefing.sections]
    assert section_ids[:3] == ["macro_fed", "big_tech", "earnings"]
    assert [item.article.title for item in briefing.sections[0].items] == [macro.title]
    # ROB-502: the celebrity item is now caught by the explicit noise gate.
    assert briefing.excluded[0].relevance.reason == "noise:lifestyle"


@pytest.mark.unit
def test_format_us_news_excludes_personal_finance_and_lifestyle_rate_noise():
    from app.services.market_news_briefing_formatter import format_market_news_briefing

    savings_rate = _article(
        "Best high-yield savings interest rates today, April 30, 2026",
        market="us",
        summary="A personal finance roundup of accounts paying 4.1% APY.",
    )
    mortgage_rate = _article(
        "Mortgage rates increase to 6.3% — but home buyers are not scared away",
        market="us",
        summary="Consumer mortgage and home-buying advice rather than market-moving macro.",
    )
    fed_rate = _article(
        "Fed rate cut hopes lift S&P 500 futures before CPI report",
        market="us",
        summary="Inflation data and Treasury yields remain the macro focus.",
    )

    briefing = format_market_news_briefing(
        [savings_rate, mortgage_rate, fed_rate], market="us", limit=10
    )

    assert briefing.summary["included"] == 1
    assert briefing.sections[0].items[0].article.title == fed_rate.title
    assert {item.article.title for item in briefing.excluded} == {
        savings_rate.title,
        mortgage_rate.title,
    }
    # ROB-502: the noise gate now catches "mortgage rates ..." with an explicit
    # noise reason; other low-signal items keep low_market_relevance.
    assert all(
        item.relevance.reason == "low_market_relevance"
        or item.relevance.reason.startswith("noise:")
        for item in briefing.excluded
    )


@pytest.mark.unit
def test_format_us_news_maps_new_cnbc_core_sources_to_briefing_sections():
    from app.services.market_news_briefing_formatter import format_market_news_briefing

    earnings_feed = _article(
        "Three companies to watch before the bell",
        market="us",
        feed_source="rss_cnbc_earnings",
    )
    finance_feed = _article(
        "Regional bank credit spreads widen as loan losses rise",
        market="us",
        feed_source="rss_cnbc_finance",
    )

    briefing = format_market_news_briefing(
        [finance_feed, earnings_feed], market="us", limit=10
    )

    section_ids = [section.section_id for section in briefing.sections]
    assert section_ids == ["finance_credit_rates", "earnings"]
    earnings_item = briefing.sections[1].items[0]
    assert earnings_item.article.title == earnings_feed.title
    assert "feed_source:rss_cnbc_earnings" in earnings_item.relevance.matched_terms
    finance_item = briefing.sections[0].items[0]
    assert finance_item.article.title == finance_feed.title
    assert "feed_source:rss_cnbc_finance" in finance_item.relevance.matched_terms


@pytest.mark.unit
def test_format_us_news_does_not_force_experimental_sources_into_briefing():
    from app.services.market_news_briefing_formatter import format_market_news_briefing

    uncategorized_finviz = _article(
        "Company board announces routine annual meeting",
        market="us",
        feed_source="http_finviz_news",
    )
    market_relevant_investing = _article(
        "Analyst upgrade sends chip stocks higher before Nasdaq open",
        market="us",
        feed_source="rss_investing_stock_market_news",
        stock_symbol="NVDA",
    )

    briefing = format_market_news_briefing(
        [uncategorized_finviz, market_relevant_investing], market="us", limit=10
    )

    assert briefing.summary["included"] == 1
    assert briefing.sections[0].section_id == "big_tech"
    assert (
        briefing.sections[0].items[0].article.title == market_relevant_investing.title
    )
    assert (
        "feed_source:rss_investing_stock_market_news"
        in briefing.sections[0].items[0].relevance.matched_terms
    )
    assert briefing.excluded[0].article.title == uncategorized_finviz.title
    assert briefing.excluded[0].relevance.reason == "uncategorized_market_news"


@pytest.mark.unit
def test_format_kr_news_groups_preopen_sector_disclosure_and_flow():
    from app.services.market_news_briefing_formatter import format_market_news_briefing

    preopen = _article(
        "코스피 장전 주요 뉴스: 환율 하락과 반도체 강세",
        market="kr",
        summary="장전 시황과 지수 흐름이 투자심리에 영향을 준다.",
    )
    sector = _article(
        "2차전지 업종 강세, 배터리 소재 테마 부각",
        market="kr",
        summary="업종/테마 순환매가 나타난다.",
    )
    disclosure = _article(
        "삼성전자 신규 공급계약 공시 발표",
        market="kr",
        summary="기업 공시와 계약 뉴스.",
        stock_symbol="005930",
    )
    flow = _article(
        "외국인 순매수 확대, 기관 수급도 개선",
        market="kr",
        summary="수급 개선과 관심종목 영향.",
    )

    briefing = format_market_news_briefing(
        [flow, disclosure, sector, preopen], market="kr", limit=10
    )

    assert briefing.summary["included"] == 4
    assert [section.section_id for section in briefing.sections] == [
        "preopen_headlines",
        "sector_theme",
        "disclosure_research",
        "flow_watchlist",
    ]


@pytest.mark.unit
def test_format_crypto_news_reuses_crypto_relevance_and_sections():
    from app.services.market_news_briefing_formatter import format_market_news_briefing

    etf = _article(
        "Bitcoin ETF inflows rebound as BTC volatility rises",
        market="crypto",
        feed_source="rss_cointelegraph",
    )
    security = _article(
        "DeFi protocol hack drains exchange wallet funds",
        market="crypto",
        feed_source="rss_coindesk",
    )
    ai_noise = _article(
        "OpenAI launches Linux coding model",
        market="crypto",
        summary="Developer tool story without blockchain or token impact.",
        feed_source="rss_decrypt",
    )

    briefing = format_market_news_briefing(
        [ai_noise, security, etf], market="crypto", limit=10
    )

    assert briefing.summary["included"] == 2
    assert briefing.summary["excluded"] == 1
    assert [section.section_id for section in briefing.sections] == [
        "btc_eth_market",
        "security_defi",
    ]
    assert briefing.sections[0].items[0].article.title == etf.title
    # ROB-502: the generic noise gate now classifies this before the crypto
    # scorer's own broad_tech_without_crypto_signal reason.
    assert briefing.excluded[0].relevance.reason == "noise:broad_tech"


@pytest.mark.unit
def test_format_crypto_news_routes_etf_institutional_to_dedicated_section():
    from app.services.market_news_briefing_formatter import format_market_news_briefing

    etf_flows = _article(
        "BlackRock ETF inflows accelerate as institutions add to reserves",
        market="crypto",
        feed_source="rss_cointelegraph",
    )

    briefing = format_market_news_briefing([etf_flows], market="crypto", limit=10)

    assert briefing.summary["included"] == 1
    assert [section.section_id for section in briefing.sections] == [
        "etf_institutional"
    ]
    assert briefing.sections[0].title == "ETF / Institutional Flows"
    # Plural surface forms are listed explicitly: matching is whole-word, so
    # "inflows"/"reserves" no longer count as the singular terms.
    assert briefing.sections[0].items[0].relevance.matched_terms == [
        "blackrock",
        "etf",
        "inflows",
        "reserves",
    ]


@pytest.mark.asyncio
@pytest.mark.unit
async def test_market_news_briefing_filter_formats_us_sections_for_mcp():
    from unittest.mock import AsyncMock, patch

    from app.mcp_server.tooling.news_handlers import _get_market_news_impl

    rows = [
        _article(
            "Fed rate cut hopes lift S&P 500 futures before CPI report",
            market="us",
        ),
        _article(
            "Celebrity mansion sells after renovation show",
            market="us",
        ),
    ]

    with patch(
        "app.mcp_server.tooling.news_handlers.get_news_articles",
        new=AsyncMock(return_value=(rows, 2)),
    ):
        result = await _get_market_news_impl(
            market="us",
            hours=24,
            limit=10,
            briefing_filter=True,
        )

    assert result["count"] == 1
    assert result["briefing_filter"] is True
    assert result["briefing_summary"]["included"] == 1
    assert result["briefing_sections"][0]["section_id"] == "macro_fed"
    # ROB-502: the celebrity/lifestyle item is now caught by the noise gate
    # (excluded_reason) before briefing relevance scoring.
    assert result["excluded_news"][0]["excluded_reason"] == "noise:lifestyle"
