"""Tests for news-ingestor bulk ingestion and readiness (ROB-46)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient


def _make_test_app() -> FastAPI:
    from app.routers.news_analysis import router

    app = FastAPI()
    app.include_router(router)
    return app


def _sample_payload() -> dict:
    return {
        "ingestion_run": {
            "run_uuid": "run-rob-46",
            "market": "kr",
            "feed_set": "kr-core",
            "started_at": "2026-04-30T01:42:31+00:00",
            "finished_at": "2026-04-30T01:42:37+00:00",
            "source_counts": {
                "browser_naver_mainnews": 1,
                "browser_naver_research": 1,
            },
        },
        "articles": [
            {
                "fingerprint": "fp-1",
                "market": "kr",
                "source": "browser_naver_mainnews",
                "title": "시장 뉴스",
                "url": "https://n.news.naver.com/mnews/article/001/1",
                "canonical_url": "https://n.news.naver.com/mnews/article/001/1",
                "publisher": "연합뉴스",
                "published_at": "2026-04-30T10:32:00+09:00",
                "summary": "요약",
                "raw": {"row_index": 0},
            }
        ],
    }


@pytest.mark.unit
def test_duplicate_article_values_keep_later_content_and_revision_time():
    from app.services.llm_news_service import _merge_batch_article_values

    first_received = datetime(2026, 11, 26, 1, 0, tzinfo=UTC)
    later_received = datetime(2026, 11, 26, 1, 1, tzinfo=UTC)
    first = {
        "title": "Initial title",
        "source": None,
        "author": None,
        "article_content": None,
        "summary": None,
        "stock_symbol": None,
        "stock_name": None,
        "keywords": ["fingerprint:one"],
        "provider_article_id": None,
        "source_document_ids": None,
        "article_published_at": None,
        "published_at_raw": None,
        "published_offset": None,
        "published_at": None,
        "published_precision": None,
        "published_at_reason": None,
        "first_received_at": first_received,
        "created_at": first_received,
    }
    later = {
        **first,
        "title": "Revised title",
        "article_content": "Later body",
        "summary": "Later summary",
        "first_received_at": later_received,
        "created_at": later_received,
    }

    merged = _merge_batch_article_values(first, later)

    assert merged["title"] == "Revised title"
    # hk 8669: article_content is no longer folded from later payloads.
    assert merged.get("article_content") is None
    assert merged["summary"] == "Later summary"
    assert merged["first_received_at"] == first_received
    assert merged["revised_at"] == later_received


class TestNewsIngestorSchemas:
    def test_news_ingestor_bulk_schema_maps_payload(self):
        from app.schemas.news import NewsBulkIngestRequest

        request = NewsBulkIngestRequest.model_validate(_sample_payload())

        assert request.ingestion_run.run_uuid == "run-rob-46"
        assert request.ingestion_run.market == "kr"
        assert request.articles[0].market == "kr"
        assert request.articles[0].feed_source == "browser_naver_mainnews"
        assert request.articles[0].source == "연합뉴스"
        assert request.articles[0].url == "https://n.news.naver.com/mnews/article/001/1"
        assert request.articles[0].keywords == [
            "fingerprint:fp-1",
            "canonical_url:https://n.news.naver.com/mnews/article/001/1",
        ]

    def test_blank_canonical_url_does_not_override_valid_url(self):
        from app.schemas.news import NewsBulkIngestRequest

        payload = _sample_payload()
        payload["articles"][0]["canonical_url"] = "   "
        request = NewsBulkIngestRequest.model_validate(payload)

        assert request.articles[0].url == "https://n.news.naver.com/mnews/article/001/1"
        assert request.articles[0].canonical_url is None
        assert request.articles[0].keywords == ["fingerprint:fp-1"]

    def test_news_ingestion_run_model_has_required_columns(self):
        from app.models.news import NewsIngestionRun

        run = NewsIngestionRun(
            run_uuid="run-rob-46",
            market="kr",
            feed_set="kr-core",
            started_at=datetime(2026, 4, 30, 1, 42, 31),
            finished_at=datetime(2026, 4, 30, 1, 42, 37),
            status="success",
            source_counts={"browser_naver_mainnews": 20},
            inserted_count=12,
            skipped_count=39,
        )

        assert run.run_uuid == "run-rob-46"
        assert run.source_counts == {"browser_naver_mainnews": 20}
        assert run.inserted_count == 12
        assert run.skipped_count == 39

    def test_news_article_model_has_market_scope(self):
        from app.models.news import NewsArticle

        article = NewsArticle(
            url="https://cointelegraph.com/news/example",
            title="Bitcoin ETF update",
            market="crypto",
            feed_source="rss_cointelegraph",
            scraped_at=datetime(2026, 5, 1, 5, 0, 0),
            created_at=datetime(2026, 5, 1, 5, 0, 0),
        )

        assert article.market == "crypto"

    def test_ingestor_article_values_include_market_scope(self):
        from app.schemas.news import NewsBulkIngestRequest
        from app.services.llm_news_service import _article_values_from_ingestor_payload

        payload = _sample_payload()
        payload["ingestion_run"]["market"] = "crypto"
        payload["ingestion_run"]["feed_set"] = "crypto-core"
        payload["articles"][0]["market"] = "crypto"
        payload["articles"][0]["source"] = "rss_cointelegraph"
        payload["articles"][0]["publisher"] = "Cointelegraph"

        request = NewsBulkIngestRequest.model_validate(payload)
        values = _article_values_from_ingestor_payload(request.articles[0])

        assert values["market"] == "crypto"
        assert values["feed_source"] == "rss_cointelegraph"


class TestNewsIngestorRouter:
    def test_new_bulk_ingest_endpoint_exists_without_breaking_legacy_bulk(self):
        app = _make_test_app()
        routes = {route.path for route in app.routes}

        assert "/api/v1/news/bulk" in routes
        assert "/api/v1/news/ingest/bulk" in routes
        assert "/api/v1/news/readiness" in routes

    def test_bulk_ingest_endpoint_delegates_to_service(self):
        app = _make_test_app()
        client = TestClient(app)

        with patch(
            "app.routers.news_analysis.ingest_news_ingestor_bulk",
            new=AsyncMock(
                return_value=SimpleNamespace(
                    success=True,
                    run_uuid="run-rob-46",
                    inserted_count=1,
                    skipped_count=0,
                    skipped_urls=[],
                )
            ),
        ) as mock_ingest:
            response = client.post("/api/v1/news/ingest/bulk", json=_sample_payload())

        assert response.status_code == 201
        assert response.json()["inserted_count"] == 1
        mock_ingest.assert_awaited_once()

    def test_list_news_endpoint_accepts_market_filter(self):
        app = _make_test_app()
        client = TestClient(app)

        with patch(
            "app.routers.news_analysis.get_news_articles",
            new=AsyncMock(return_value=([], 0)),
        ) as mock_get_news:
            response = client.get("/api/v1/news?market=crypto&limit=5")

        assert response.status_code == 200
        mock_get_news.assert_awaited_once()
        assert mock_get_news.await_args.kwargs["market"] == "crypto"

    def test_readiness_endpoint_returns_service_result(self):
        app = _make_test_app()
        client = TestClient(app)
        generated_at = datetime(2026, 4, 30, 10, 0, tzinfo=UTC)

        with patch(
            "app.routers.news_analysis.get_news_readiness",
            new=AsyncMock(
                return_value=SimpleNamespace(
                    market="kr",
                    is_ready=True,
                    is_stale=False,
                    latest_run_uuid="run-rob-46",
                    latest_status="success",
                    latest_finished_at=generated_at,
                    latest_article_published_at=generated_at,
                    source_counts={"browser_naver_mainnews": 20},
                    warnings=[],
                    max_age_minutes=180,
                )
            ),
        ):
            response = client.get("/api/v1/news/readiness?market=kr")

        assert response.status_code == 200
        assert response.json()["is_ready"] is True
        assert response.json()["latest_run_uuid"] == "run-rob-46"


class TestNewsReadinessPreopenIntegration:
    def test_unfinished_latest_run_is_not_ready(self):
        from app.models.news import NewsIngestionRun
        from app.services.llm_news_service import _news_readiness_payload

        run = NewsIngestionRun(
            run_uuid="unfinished",
            market="kr",
            feed_set="kr-core",
            started_at=datetime.now(UTC),
            finished_at=None,
            status="success",
            source_counts={"browser_naver_mainnews": 20},
            inserted_count=20,
            skipped_count=0,
            created_at=datetime.now(UTC),
        )

        result = _news_readiness_payload(
            market="kr",
            latest_run=run,
            latest_article_published_at=datetime.now(UTC),
            max_age_minutes=180,
        )

        assert result.is_ready is False
        assert "news_run_unfinished" in result.warnings

    def test_empty_source_counts_are_not_ready(self):
        from app.models.news import NewsIngestionRun
        from app.services.llm_news_service import _news_readiness_payload

        run = NewsIngestionRun(
            run_uuid="empty-sources",
            market="kr",
            feed_set="kr-core",
            started_at=datetime.now(UTC),
            finished_at=datetime.now(UTC),
            status="success",
            source_counts={},
            inserted_count=0,
            skipped_count=0,
            created_at=datetime.now(UTC),
        )

        result = _news_readiness_payload(
            market="kr",
            latest_run=run,
            latest_article_published_at=datetime.now(UTC),
            max_age_minutes=180,
        )

        assert result.is_ready is False
        assert "news_sources_empty" in result.warnings

    @pytest.mark.asyncio
    @pytest.mark.unit
    async def test_preopen_dashboard_adds_news_stale_warning(self):
        from app.services import preopen_dashboard_service, research_run_service

        run = SimpleNamespace(
            id=1,
            run_uuid=uuid4(),
            user_id=7,
            market_scope="kr",
            stage="preopen",
            status="open",
            source_profile="roadmap",
            strategy_name="Morning scan",
            notes=None,
            market_brief={"summary": "Cautious"},
            source_freshness={"existing": {"ok": True}},
            source_warnings=[],
            advisory_links=[],
            generated_at=datetime.now(UTC),
            created_at=datetime.now(UTC),
            candidates=[],
            reconciliations=[],
        )
        readiness = SimpleNamespace(
            market="kr",
            is_ready=False,
            is_stale=True,
            latest_run_uuid="run-old",
            latest_status="success",
            latest_finished_at=datetime.now(UTC) - timedelta(hours=8),
            latest_article_published_at=datetime.now(UTC) - timedelta(hours=8),
            source_counts={"browser_naver_mainnews": 20},
            warnings=["news_stale"],
            max_age_minutes=180,
        )

        with (
            patch.object(
                research_run_service,
                "get_latest_research_run",
                new=AsyncMock(return_value=run),
            ),
            patch.object(
                preopen_dashboard_service,
                "_linked_sessions",
                new=AsyncMock(return_value=[]),
            ),
            patch.object(
                preopen_dashboard_service,
                "get_news_readiness",
                new=AsyncMock(return_value=readiness),
            ),
            patch.object(
                preopen_dashboard_service,
                "get_latest_news_preview",
                new=AsyncMock(return_value=[]),
            ),
            patch.object(
                preopen_dashboard_service,
                "_build_market_news_briefing",
                new=AsyncMock(return_value=None),
            ),
        ):
            result = await preopen_dashboard_service.get_latest_preopen_dashboard(
                db=AsyncMock(),
                user_id=7,
                market_scope="kr",
            )

        assert "news_stale" in result.source_warnings
        assert result.source_freshness is not None
        assert result.source_freshness["news"]["is_stale"] is True
        assert result.source_freshness["news"]["latest_run_uuid"] == "run-old"


def test_news_article_related_symbol_model_contract():
    from app.models.news import NewsArticleRelatedSymbol

    constraints = {
        constraint.name for constraint in NewsArticleRelatedSymbol.__table__.constraints
    }
    indexes = {index.name for index in NewsArticleRelatedSymbol.__table__.indexes}

    assert "ck_news_article_related_symbols_market" in constraints
    assert "uq_news_article_related_symbols_article_market_symbol_source" in constraints
    assert "ix_news_article_related_symbols_article_rank" in indexes
    assert "ix_news_article_related_symbols_market_symbol_article" in indexes
    assert "ck_news_article_related_symbols_relation_type" in constraints
    assert "ck_news_article_related_symbols_relation_evidence" in constraints
    assert NewsArticleRelatedSymbol.relation_type.property.columns[0].nullable
    assert NewsArticleRelatedSymbol.relation_evidence.property.columns[0].nullable


def test_related_symbol_values_from_ingestor_payload_normalizes_multiple_candidates():
    from app.schemas.news import NewsBulkIngestRequest
    from app.services.llm_news_service import (
        _related_symbol_values_from_ingestor_payload,
    )

    payload = _sample_payload()
    payload["articles"][0]["raw"] = {
        "stock_candidates": [
            {
                "code": "5930",
                "market": "kr",
                "name": "삼성전자",
                "matched_term": "삼전",
                "score": "0.91",
                "rank": 2,
            },
            {
                "symbol": "aapl",
                "market": "us",
                "display_name": "Apple",
                "term": "Apple",
                "score": 0.8,
                "rank": 1,
            },
        ]
    }
    request = NewsBulkIngestRequest.model_validate(payload)

    rows = _related_symbol_values_from_ingestor_payload(
        article_id=123, article_data=request.articles[0]
    )

    assert [(row["market"], row["symbol"]) for row in rows] == [
        ("us", "AAPL"),
        ("kr", "005930"),
    ]
    assert rows[1]["display_name"] == "삼성전자"
    assert rows[1]["matched_term"] == "삼전"
    assert rows[1]["score"] == pytest.approx(0.91)
    assert rows[1]["source"] == "candidate_metadata"
    # hk 6968: a candidate naming no relation is unknown, not "direct".
    assert rows[1]["relation_type"] is None
    assert rows[1]["relation_evidence"]["kind"] == "provider_candidate"
    assert rows[1]["relation_evidence"]["judgment_state"] == "pending"


def test_related_symbol_values_from_ingestor_payload_rejects_open_relation_values():
    from app.schemas.news import NewsBulkIngestRequest
    from app.services.llm_news_service import (
        _related_symbol_values_from_ingestor_payload,
    )

    payload = _sample_payload()
    payload["articles"][0]["raw"] = {
        "stock_candidates": [
            {"symbol": "005930", "market": "kr", "relation_type": "competitor"}
        ]
    }
    request = NewsBulkIngestRequest.model_validate(payload)
    rows = _related_symbol_values_from_ingestor_payload(
        article_id=1, article_data=request.articles[0]
    )
    assert rows == []


def test_related_symbol_values_from_ingestor_payload_drops_invalid_and_url_metadata():
    from app.schemas.news import NewsBulkIngestRequest
    from app.services.llm_news_service import (
        _related_symbol_values_from_ingestor_payload,
    )

    payload = _sample_payload()
    payload["articles"][0]["raw"] = {
        "stock_candidates": [
            {"symbol": "", "market": "kr"},
            {"symbol": "035420", "market": "unsupported"},
            "canonical_url:https://finance.naver.com/market_info_read.naver",
            {"symbol": "www.naver.com", "market": "us"},
        ]
    }
    request = NewsBulkIngestRequest.model_validate(payload)

    rows = _related_symbol_values_from_ingestor_payload(
        article_id=123, article_data=request.articles[0]
    )

    assert rows == []


def test_related_symbol_values_from_ingestor_payload_dedupes_deterministically():
    from app.schemas.news import NewsBulkIngestRequest
    from app.services.llm_news_service import (
        _related_symbol_values_from_ingestor_payload,
    )

    payload = _sample_payload()
    payload["articles"][0]["raw"] = {
        "stock_candidates": [
            {"symbol": "005930", "market": "kr", "score": 0.5, "rank": 3},
            {"symbol": "5930", "market": "kr", "score": 0.9, "rank": 2},
            {"symbol": "005930", "market": "kr", "score": 0.95, "rank": 2},
        ]
    }
    request = NewsBulkIngestRequest.model_validate(payload)

    rows = _related_symbol_values_from_ingestor_payload(
        article_id=123, article_data=request.articles[0]
    )

    assert len(rows) == 1
    assert rows[0]["symbol"] == "005930"
    assert rows[0]["rank"] == 2
    assert rows[0]["score"] == pytest.approx(0.95)


def test_related_symbol_values_from_ingestor_payload_missing_raw_returns_empty():
    from app.schemas.news import NewsBulkIngestRequest
    from app.services.llm_news_service import (
        _related_symbol_values_from_ingestor_payload,
    )

    payload = _sample_payload()
    payload["articles"][0]["raw"] = {}
    request = NewsBulkIngestRequest.model_validate(payload)

    assert (
        _related_symbol_values_from_ingestor_payload(
            article_id=123, article_data=request.articles[0]
        )
        == []
    )
