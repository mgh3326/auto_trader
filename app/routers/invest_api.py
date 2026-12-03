"""ROB-123 — read-only `/invest/api`.

이 라우터는 `InvestHomeService` 만 의존하고 broker / KIS / Upbit 클라이언트를 직접
import 하지 않는다. order / watch / scheduler / mutation 경로 import 금지.
"""

from __future__ import annotations

import re
import time as monotonic_time
from collections import OrderedDict
from datetime import UTC, date, datetime, time
from typing import Annotated, Any, Literal

import sentry_sdk
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import AsyncSessionLocal, get_db
from app.routers.dependencies import get_authenticated_user
from app.schemas.invest_account_panel import AccountPanelResponse
from app.schemas.invest_action_readiness import KrActionReadinessResponse
from app.schemas.invest_benchmark_gap import BenchmarkGapMatrixResponse
from app.schemas.invest_calendar import (
    CalendarResponse,
    CalendarTab,
    WeeklySummaryResponse,
)
from app.schemas.invest_common_preferred_disparity import (
    CommonPreferredDisparityResponse,
)
from app.schemas.invest_coverage import CoverageMarket, InvestCoverageResponse
from app.schemas.invest_crypto import (
    CryptoDashboardResponse,
    NaverCryptoReferenceResponse,
)
from app.schemas.invest_feed_news import FeedNewsResponse, FeedTab, FeedTopic
from app.schemas.invest_feed_research import (
    FeedResearchFilters,
    FeedResearchResponse,
    FeedResearchTab,
)
from app.schemas.invest_fx_dashboard import FxDashboardResponse
from app.schemas.invest_home import InvestHomeResponse
from app.schemas.invest_market_dashboard import MarketDashboardResponse
from app.schemas.invest_market_parity import InvestMarketParityResponse
from app.schemas.invest_momentum_events import (
    MomentumCandidateItem,
    MomentumCandidatesResponse,
    MomentumCoverageResponse,
    MomentumEventItem,
    MomentumEventsResponse,
    ThemeEventItem,
    ThemeEventsResponse,
)
from app.schemas.invest_screener import (
    ScreenerPresetsResponse,
    ScreenerResultsResponse,
)
from app.schemas.invest_sector_strength import SectorStrengthResponse
from app.schemas.invest_signals import SignalsResponse, SignalTab
from app.schemas.invest_stock_detail import (
    StockDetailCandlesResponse,
    StockDetailOrdersResponse,
    StockDetailResponse,
)
from app.schemas.invest_stock_detail_recommendation import (
    StockDetailRecommendationResponse,
)
from app.schemas.invest_stock_detail_research_consensus import (
    StockDetailResearchConsensusResponse,
)
from app.schemas.investment_reports import StockDetailOrderLedgerResponse
from app.schemas.investor_flow import InvestorFlowResponse
from app.services.invest_benchmark_gap_service import (
    build_benchmark_gap_matrix_from_coverage,
)
from app.services.invest_coverage_service import build_invest_coverage
from app.services.invest_crypto_naver_adapter import build_naver_crypto_reference
from app.services.invest_home_service import (
    InvestHomeService,
    PortfolioSnapshotUnavailableError,
)
from app.services.invest_momentum_events.coverage_service import build_momentum_coverage
from app.services.invest_momentum_events.repository import (
    InvestMomentumEventSnapshotsRepository,
)
from app.services.invest_screener_snapshots.coverage_service import build_coverage
from app.services.invest_sector_strength import build_sector_strength
from app.services.invest_view_model.account_panel_service import build_account_panel
from app.services.invest_view_model.action_readiness_service import (
    build_kr_action_readiness,
)
from app.services.invest_view_model.calendar_service import build_calendar
from app.services.invest_view_model.common_preferred_disparity_service import (
    build_common_preferred_disparity,
)
from app.services.invest_view_model.crypto_dashboard_service import (
    build_crypto_dashboard,
)
from app.services.invest_view_model.feed_news_service import build_feed_news
from app.services.invest_view_model.feed_research_service import build_feed_research
from app.services.invest_view_model.fx_dashboard_service import build_fx_dashboard
from app.services.invest_view_model.investor_flow_service import (
    build_investor_flow_cards,
)
from app.services.invest_view_model.market_dashboard_service import (
    build_market_dashboard,
)
from app.services.invest_view_model.market_parity_service import build_market_parity
from app.services.invest_view_model.relation_resolver import build_relation_resolver
from app.services.invest_view_model.screener_service import (
    build_screener_presets,
    build_screener_results,
)
from app.services.invest_view_model.signals_service import build_signals
from app.services.invest_view_model.stock_detail_candles_service import (
    UnsupportedPeriod,
    build_stock_detail_candles,
)
from app.services.invest_view_model.stock_detail_orders_service import (
    build_stock_detail_orders,
)
from app.services.invest_view_model.stock_detail_providers import (
    make_snapshot_symbol_holding_provider,
    stock_detail_candle_provider,
)
from app.services.invest_view_model.stock_detail_recommendation_service import (
    build_stock_detail_recommendation,
)
from app.services.invest_view_model.stock_detail_research_consensus_service import (
    build_stock_detail_research_consensus,
)
from app.services.invest_view_model.stock_detail_service import (
    StockDetailProviders,
    build_stock_detail,
)
from app.services.invest_view_model.stock_detail_symbol_resolver import (
    SymbolNotFound,
    resolve_symbol,
)
from app.services.invest_view_model.weekly_summary_service import build_weekly_summary
from app.services.investment_reports.linked_orders import (
    list_live_orders_for_symbol,
)


def _parse_paper_sources(value: str | None) -> frozenset[str] | None:
    """Parse comma-separated paper source identifiers into a frozenset.

    Returns None when value is None or empty — meaning "all paper sources"
    when include_paper is True.
    """
    if not value:
        return None
    parts = [part.strip() for part in value.split(",") if part.strip()]
    return frozenset(parts) if parts else None


router = APIRouter(prefix="/invest/api", tags=["invest"])


@router.get("/sector-strength", response_model=SectorStrengthResponse)
async def get_sector_strength(
    user: Annotated[Any, Depends(get_authenticated_user)],
) -> SectorStrengthResponse:
    """Read-only sector strength from the repository's own daily candles."""
    _ = user
    # Authentication may query in its own session. This fresh session makes
    # READ ONLY the first statement in the data transaction.
    async with AsyncSessionLocal() as db:
        return await build_sector_strength(db)


_RUM_MAX_BODY_BYTES = 2_048
_RUM_RATE_WINDOW_SECONDS = 5.0
_RUM_RATE_CAPACITY = 1_024
_RUM_PATH_MAX_LENGTH = 120
_RUM_PATH_RE = re.compile(r"^/[A-Za-z0-9_/:.-]*$")
_RUM_UUID_SEGMENT_RE = re.compile(
    r"^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$", re.IGNORECASE
)
_RUM_NUMERIC_SEGMENT_RE = re.compile(r"^\d+$")
_RUM_SYMBOL_PARENTS = frozenset(
    {"symbol", "symbols", "ticker", "tickers", "instrument", "instruments"}
)


def normalize_invest_rum_path(path: str) -> str | None:
    """Template dynamic path segments before they reach Sentry tags.

    This mirrors the SPA normalizer. Returning ``None`` deliberately makes an
    unknown or malformed value invalid rather than accepting a raw identifier.
    """
    if not path.startswith("/"):
        return None
    segments = path.split("/")
    normalized: list[str] = []
    for index, segment in enumerate(segments):
        parent = segments[index - 1].lower() if index else ""
        if _RUM_UUID_SEGMENT_RE.fullmatch(segment):
            normalized.append(":id")
        elif parent in _RUM_SYMBOL_PARENTS and segment:
            normalized.append(":symbol")
        elif _RUM_NUMERIC_SEGMENT_RE.fullmatch(segment):
            normalized.append(":id")
        else:
            normalized.append(segment)
    return "/".join(normalized)


def _require_normalized_rum_path(value: str) -> str:
    normalized = normalize_invest_rum_path(value)
    if normalized != value:
        raise ValueError("RUM paths must use bounded templates")
    if len(value) > _RUM_PATH_MAX_LENGTH or not _RUM_PATH_RE.fullmatch(value):
        raise ValueError("RUM paths must be bounded")
    return value


class InvestRumPayload(BaseModel):
    """Small, low-cardinality navigation summary emitted by the invest SPA."""

    model_config = ConfigDict(extra="forbid")

    route: str
    n_requests: int = Field(ge=0, le=200)
    wall_ms: float = Field(ge=0, le=300_000)
    slowest: str
    pending_requests: int = Field(default=0, ge=0, le=200)
    truncated: bool = False
    # Only pagehide beacon and keepalive fallback submissions include this.
    # It is accepted solely for CSRF validation and is never tagged or logged.
    csrf_token: str | None = Field(default=None, min_length=1, max_length=512)

    @field_validator("route", "slowest")
    @classmethod
    def require_normalized_paths(cls, value: str) -> str:
        return _require_normalized_rum_path(value)

    @field_validator("slowest")
    @classmethod
    def require_invest_api_slowest(cls, value: str) -> str:
        if not value.startswith("/invest/api/"):
            raise ValueError("RUM slowest path must be an invest API route")
        return value


class _InvestRumRateGate:
    """Bounded, per-process per-user gate; telemetry must never amplify load."""

    def __init__(self) -> None:
        self._last_seen: OrderedDict[int, float] = OrderedDict()

    def allow(self, user_id: int, now: float) -> bool:
        previous = self._last_seen.get(user_id)
        if previous is not None and now - previous < _RUM_RATE_WINDOW_SECONDS:
            return False
        self._last_seen[user_id] = now
        self._last_seen.move_to_end(user_id)
        while len(self._last_seen) > _RUM_RATE_CAPACITY:
            self._last_seen.popitem(last=False)
        return True


_rum_rate_gate = _InvestRumRateGate()


async def _read_invest_rum_payload(request: Request) -> InvestRumPayload:
    content_length = request.headers.get("content-length")
    if content_length is None:
        raise HTTPException(
            status_code=status.HTTP_411_LENGTH_REQUIRED,
            detail="Content-Length required",
        )
    try:
        declared_size = int(content_length)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid Content-Length",
        ) from exc
    if declared_size < 0 or declared_size > _RUM_MAX_BODY_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail="RUM payload too large",
        )

    body = await request.body()
    if len(body) > _RUM_MAX_BODY_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail="RUM payload too large",
        )
    try:
        return InvestRumPayload.model_validate_json(body)
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid RUM payload",
        ) from exc


def get_invest_home_service(
    db: Annotated[AsyncSession, Depends(get_db)],
) -> InvestHomeService:
    from app.core.config import settings
    from app.services.invest_home_readers import (
        AlpacaPaperHomeReader,
        KISHomeReader,
        KISMockHomeReader,
        ManualHomeReader,
        SafeKISClient,
        TossApiHomeReader,
        UpbitHomeReader,
    )
    from app.services.invest_quote_service import InvestQuoteService
    from app.services.portfolio_snapshot_cache import (
        get_shared_portfolio_snapshot_cache,
    )

    kis_client = SafeKISClient()
    quote_service = InvestQuoteService(kis_client, db)

    return InvestHomeService(
        kis_reader=KISHomeReader(db),
        upbit_reader=UpbitHomeReader(db),
        manual_reader=ManualHomeReader(db, quote_service=quote_service),
        toss_api_reader=TossApiHomeReader()
        if bool(getattr(settings, "toss_api_enabled", False))
        else None,
        paper_readers=[KISMockHomeReader(), AlpacaPaperHomeReader()],
        snapshot_cache=get_shared_portfolio_snapshot_cache(),
    )


def get_screener_service_dep():
    """Lazy DI for the existing read-only screening service.

    The import is intentionally inside the function so that importing the
    router module does not transitively load `app.services.screener_service`
    and its `app.services.kis*` chain — see tests/test_invest_api_router_safety.py.
    """
    from app.services.screener_service import ScreenerService

    return ScreenerService()


@router.get("/home")
async def get_home(
    user: Annotated[Any, Depends(get_authenticated_user)],
    service: Annotated[InvestHomeService, Depends(get_invest_home_service)],
    include_paper: Annotated[bool, Query(alias="includePaper")] = False,
    paper_sources: Annotated[str | None, Query(alias="paperSources")] = None,
) -> InvestHomeResponse:
    try:
        return await service.get_home(
            user_id=user.id,
            include_paper=include_paper,
            paper_sources=_parse_paper_sources(paper_sources),
        )
    except PortfolioSnapshotUnavailableError as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "error_code": exc.error_code,
                "source": "portfolio_snapshot",
                "unavailable_reason": exc.reason,
                "manual_pairs_available": bool(exc.manual_pairs),
            },
        ) from exc


@router.post("/rum", status_code=status.HTTP_204_NO_CONTENT)
async def record_invest_rum(
    request: Request,
    user: Annotated[Any, Depends(get_authenticated_user)],
) -> Response:
    """Record a bounded, authenticated browser navigation summary.

    This is deliberately not persisted: Sentry aggregates the low-cardinality
    tags and the endpoint has a strict per-user process-local throttle.
    """
    payload = await _read_invest_rum_payload(request)
    user_id = int(user.id)
    if not _rum_rate_gate.allow(user_id, monotonic_time.monotonic()):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="RUM rate limit exceeded",
        )

    with sentry_sdk.new_scope() as scope:
        scope.set_tag("route", payload.route)
        scope.set_tag("n_requests", str(payload.n_requests))
        scope.set_tag("wall_ms", f"{payload.wall_ms:.1f}")
        scope.set_tag("slowest", payload.slowest)
        if payload.truncated:
            scope.set_tag("truncated", "true")
            scope.set_tag("pending_requests", str(payload.pending_requests))
        sentry_sdk.capture_message("invest.rum", level="info")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/market")
async def get_market_dashboard(
    user: Annotated[Any, Depends(get_authenticated_user)],
) -> MarketDashboardResponse:
    """Read-only Naver-style market/index dashboard source (ROB-198)."""
    _ = user
    return await build_market_dashboard()


@router.get("/market-parity")
@router.get("/market/parity")
async def get_market_parity(
    user: Annotated[Any, Depends(get_authenticated_user)],
    market: Literal["kr"] = Query("kr"),
    include_disabled: Annotated[bool, Query(alias="includeDisabled")] = True,
    limit: int = Query(20, ge=1, le=20),
) -> InvestMarketParityResponse:
    """Read-only market parity cards; no broker/order/watch mutations."""
    _ = user
    try:
        return await build_market_parity(
            market=market,
            include_disabled=include_disabled,
            limit=limit,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/market/fx/dashboard")
async def get_fx_dashboard(
    user: Annotated[Any, Depends(get_authenticated_user)],
) -> FxDashboardResponse:
    """Read-only FX·macro dashboard contract fixture (ROB-216)."""
    _ = user
    return await build_fx_dashboard()


@router.get("/crypto/dashboard")
async def get_crypto_dashboard(
    user: Annotated[Any, Depends(get_authenticated_user)],
    service: Annotated[InvestHomeService, Depends(get_invest_home_service)],
    db: Annotated[AsyncSession, Depends(get_db)],
    limit: int = Query(20, ge=1, le=50),
    include_paper: Annotated[bool, Query(alias="includePaper")] = False,
    paper_sources: Annotated[str | None, Query(alias="paperSources")] = None,
) -> CryptoDashboardResponse:
    """Read-only crypto dashboard; never syncs or mutates broker/order state."""
    held_pairs = await _held_pairs_for_badges(
        service,
        user_id=user.id,
        include_paper=include_paper,
        paper_sources=_parse_paper_sources(paper_sources),
    )
    resolver = await build_relation_resolver(db, user_id=user.id, held_pairs=held_pairs)
    return await build_crypto_dashboard(
        db=db,
        user_id=user.id,
        resolver=resolver,
        limit=limit,
    )


@router.get("/crypto/naver-reference")
async def get_crypto_naver_reference(
    user: Annotated[Any, Depends(get_authenticated_user)],
    service: Annotated[InvestHomeService, Depends(get_invest_home_service)],
    db: Annotated[AsyncSession, Depends(get_db)],
    symbol: str | None = Query(None, description="Optional KRW pair or base symbol"),
    limit: int = Query(20, ge=1, le=50),
    include_paper: Annotated[bool, Query(alias="includePaper")] = False,
    paper_sources: Annotated[str | None, Query(alias="paperSources")] = None,
) -> NaverCryptoReferenceResponse:
    """Read-only Naver-style crypto reference adapter.

    This endpoint aggregates source-labeled public/read-model data and fixture
    metadata only. It never syncs, submits orders, mutates watch/order-intent
    state, or writes production data.
    """
    held_pairs = await _held_pairs_for_badges(
        service,
        user_id=user.id,
        include_paper=include_paper,
        paper_sources=_parse_paper_sources(paper_sources),
    )
    resolver = await build_relation_resolver(db, user_id=user.id, held_pairs=held_pairs)
    return await build_naver_crypto_reference(
        db=db,
        symbol=symbol,
        limit=limit,
        resolver=resolver,
    )


@router.get("/coverage")
async def get_invest_coverage(
    user: Annotated[Any, Depends(get_authenticated_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    market: CoverageMarket = Query("kr"),
    symbols: str = Query(
        "", description="Optional comma-separated symbols for per-symbol coverage"
    ),
    as_of: Annotated[date | None, Query(alias="asOf")] = None,
) -> InvestCoverageResponse:
    """Read-only Toss-parity data coverage dashboard source (ROB-192)."""
    _ = user
    symbol_list = [part.strip() for part in symbols.split(",") if part.strip()]
    try:
        return await build_invest_coverage(
            db,
            market=market,
            symbols=symbol_list,
            as_of=as_of,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/coverage/benchmark-gap")
async def get_invest_coverage_benchmark_gap(
    user: Annotated[Any, Depends(get_authenticated_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    market: CoverageMarket = Query("kr"),
    as_of: Annotated[date | None, Query(alias="asOf")] = None,
) -> BenchmarkGapMatrixResponse:
    """ROB-271 — read-only Toss/Naver benchmark data-sourcing gap matrix.

    Layered adapter over /invest/api/coverage. No broker/order/watch/scheduler
    side effects. Does not mutate or backfill anything.
    """
    _ = user
    try:
        coverage = await build_invest_coverage(db, market=market, as_of=as_of)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return build_benchmark_gap_matrix_from_coverage(coverage, market=market)


@router.get("/kr/action-readiness")
async def get_kr_action_readiness(
    user: Annotated[Any, Depends(get_authenticated_user)],
    service: Annotated[InvestHomeService, Depends(get_invest_home_service)],
    db: Annotated[AsyncSession, Depends(get_db)],
    symbol: str = Query("", description="Optional six-digit KR equity symbol"),
    include_paper: Annotated[bool, Query(alias="includePaper")] = False,
    paper_sources: Annotated[str | None, Query(alias="paperSources")] = None,
) -> KrActionReadinessResponse:
    """Read-only KR action-report readiness/source dashboard (ROB-256)."""
    return await build_kr_action_readiness(
        db=db,
        user_id=user.id,
        home_service=service,
        symbol=symbol or None,
        include_paper=include_paper,
        paper_sources=_parse_paper_sources(paper_sources),
    )


@router.get("/account-panel")
async def get_account_panel(
    user: Annotated[Any, Depends(get_authenticated_user)],
    service: Annotated[InvestHomeService, Depends(get_invest_home_service)],
    db: Annotated[AsyncSession, Depends(get_db)],
    include_paper: Annotated[bool, Query(alias="includePaper")] = False,
    paper_sources: Annotated[str | None, Query(alias="paperSources")] = None,
) -> AccountPanelResponse:
    try:
        return await build_account_panel(
            user_id=user.id,
            db=db,
            home_service=service,
            include_paper=include_paper,
            paper_sources=_parse_paper_sources(paper_sources),
        )
    except PortfolioSnapshotUnavailableError as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "error_code": exc.error_code,
                "source": "portfolio_snapshot",
                "unavailable_reason": exc.reason,
                "manual_pairs_available": bool(exc.manual_pairs),
            },
        ) from exc


@router.get("/investor-flow")
async def get_investor_flow(
    user: Annotated[Any, Depends(get_authenticated_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    symbols: str = Query("", description="Comma-separated KR symbols"),
    market: Literal["kr"] = Query("kr"),
    as_of: Annotated[date | None, Query(alias="asOf")] = None,
    max_stale_days: Annotated[int, Query(alias="maxStaleDays", ge=0, le=30)] = 1,
) -> InvestorFlowResponse:
    _ = user
    symbol_list = [part.strip() for part in symbols.split(",") if part.strip()]
    try:
        return await build_investor_flow_cards(
            db=db,
            symbols=symbol_list,
            market=market,
            as_of=as_of,
            max_stale_days=max_stale_days,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/disparity/common-preferred")
async def get_common_preferred_disparity(
    user: Annotated[Any, Depends(get_authenticated_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    symbols: str = Query(
        "", description="Optional comma-separated KR common/preferred symbols"
    ),
    market: Literal["kr"] = Query("kr"),
    as_of: Annotated[date | None, Query(alias="asOf")] = None,
    max_stale_days: Annotated[int, Query(alias="maxStaleDays", ge=0, le=30)] = 1,
    limit: int = Query(10, ge=1, le=50),
) -> CommonPreferredDisparityResponse:
    """Read-only common/preferred-share disparity cards (ROB-250)."""
    _ = user
    if market != "kr":
        raise HTTPException(status_code=400, detail="unsupported_market")
    symbol_list = [part.strip() for part in symbols.split(",") if part.strip()]
    as_of_dt = datetime.combine(as_of, time.max, tzinfo=UTC) if as_of else None
    return await build_common_preferred_disparity(
        db=db,
        symbols=symbol_list,
        as_of=as_of_dt,
        limit=limit,
        max_stale_days=max_stale_days,
    )


StockDetailMarketParam = Literal["kr", "us", "crypto"]


@router.get("/stock-detail/{market}/{symbol}")
async def get_stock_detail(
    market: StockDetailMarketParam,
    symbol: str,
    user: Annotated[Any, Depends(get_authenticated_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    service: Annotated[InvestHomeService, Depends(get_invest_home_service)],
) -> StockDetailResponse:
    try:
        return await build_stock_detail(
            user_id=user.id,
            market=market,
            symbol=symbol,
            db=db,
            providers=StockDetailProviders(
                holding=make_snapshot_symbol_holding_provider(service)
            ),
        )
    except SymbolNotFound as exc:
        raise HTTPException(status_code=404, detail="symbol_not_found") from exc


@router.get("/stock-detail/{market}/{symbol}/research-consensus")
async def get_stock_detail_research_consensus(
    market: StockDetailMarketParam,
    symbol: str,
    user: Annotated[Any, Depends(get_authenticated_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> StockDetailResearchConsensusResponse:
    _ = user
    if market == "crypto":
        raise HTTPException(
            status_code=400,
            detail="research_consensus_supports_kr_us_only",
        )
    try:
        return await build_stock_detail_research_consensus(
            market=market,
            symbol=symbol,
            db=db,
        )
    except SymbolNotFound as exc:
        raise HTTPException(status_code=404, detail="symbol_not_found") from exc


@router.get("/stock-detail/{market}/{symbol}/recommendation")
async def get_stock_detail_recommendation(
    market: StockDetailMarketParam,
    symbol: str,
    user: Annotated[Any, Depends(get_authenticated_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> StockDetailRecommendationResponse:
    _ = user
    _ = db
    if market == "crypto":
        raise HTTPException(
            status_code=400,
            detail="research_recommendation_supports_kr_us_only",
        )
    try:
        return await build_stock_detail_recommendation(
            market=market,
            symbol=symbol,
        )
    except SymbolNotFound as exc:
        raise HTTPException(status_code=404, detail="symbol_not_found") from exc


@router.get("/stock-detail/{market}/{symbol}/candles")
async def get_stock_detail_candles(
    market: StockDetailMarketParam,
    symbol: str,
    user: Annotated[Any, Depends(get_authenticated_user)],
    period: str = Query("1d"),
    venue: Literal["KRX", "NTX"] | None = Query(None),
) -> StockDetailCandlesResponse:
    _ = user
    try:
        return await build_stock_detail_candles(
            market=market,
            symbol=symbol,
            period=period,
            provider=stock_detail_candle_provider,
            venue=venue,
        )
    except UnsupportedPeriod as exc:
        raise HTTPException(status_code=400, detail=exc.code) from exc


@router.get("/stock-detail/{market}/{symbol}/news")
async def get_stock_detail_news(
    market: StockDetailMarketParam,
    symbol: str,
    user: Annotated[Any, Depends(get_authenticated_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    limit: int = Query(30, ge=1, le=100),
    cursor: str | None = Query(None),
) -> FeedNewsResponse:
    try:
        resolved = await resolve_symbol(market, symbol, db)
    except SymbolNotFound as exc:
        raise HTTPException(status_code=404, detail="symbol_not_found") from exc
    resolver = await build_relation_resolver(db, user_id=user.id, held_pairs=[])
    return await build_feed_news(
        db=db,
        resolver=resolver,
        tab=market,
        limit=limit,
        cursor=cursor,
        include_quotes=False,
        symbol_filter=(resolved.symbol_db, market),
    )


@router.get("/stock-detail/{market}/{symbol}/orders")
async def get_stock_detail_orders(
    market: StockDetailMarketParam,
    symbol: str,
    user: Annotated[Any, Depends(get_authenticated_user)],
    limit: int = Query(30, ge=1, le=100),
    cursor: str | None = Query(None),
    days: int = Query(90, ge=1, le=365),
) -> StockDetailOrdersResponse:
    _ = user
    return await build_stock_detail_orders(
        market=market,
        symbol=symbol,
        days=days,
        limit=limit,
        cursor=cursor,
    )


@router.get("/stock-detail/{market}/{symbol}/order-ledger")
async def get_stock_detail_order_ledger(
    market: StockDetailMarketParam,
    symbol: str,
    user: Annotated[Any, Depends(get_authenticated_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    days: int = Query(90, ge=1, le=365),
    limit: int = Query(50, ge=1, le=200),
) -> StockDetailOrderLedgerResponse:
    # ROB-559 — per-symbol live order history (status + rationale + fill rollup)
    # from the 3 live order ledgers. Read-only; crypto symbol is the raw Upbit
    # pair (e.g. KRW-BTC), matched directly against LiveOrderLedger.symbol.
    _ = user
    items = await list_live_orders_for_symbol(
        db, market=market, symbol=symbol, days=days, limit=limit
    )
    return StockDetailOrderLedgerResponse(count=len(items), items=items)


async def _held_pairs_for_badges(
    service: InvestHomeService,
    *,
    user_id: int,
    include_paper: bool,
    paper_sources: frozenset[str] | None,
) -> list[tuple[str, str]]:
    """ROB-1314 — held-symbol keys for relation badges only.

    Badge-driven routes must not build the full home projection just to know
    whether a symbol is held. They consume the ROB-1310 shared portfolio
    snapshot (or the manual DB key reader); a cold/unavailable snapshot fails
    closed with the same typed 503 contract as /calendar.
    """
    try:
        return await service.get_held_pairs(
            user_id=user_id,
            include_paper=include_paper,
            paper_sources=paper_sources,
        )
    except PortfolioSnapshotUnavailableError as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "error_code": exc.error_code,
                "source": "portfolio_snapshot",
                "unavailable_reason": exc.reason,
                "manual_pairs_available": bool(exc.manual_pairs),
            },
        ) from exc


@router.get("/signals")
async def get_signals(
    user: Annotated[Any, Depends(get_authenticated_user)],
    service: Annotated[InvestHomeService, Depends(get_invest_home_service)],
    db: Annotated[AsyncSession, Depends(get_db)],
    tab: SignalTab = Query("mine"),
    limit: int = Query(20, ge=1, le=100),
    include_paper: Annotated[bool, Query(alias="includePaper")] = False,
    paper_sources: Annotated[str | None, Query(alias="paperSources")] = None,
) -> SignalsResponse:
    held_pairs = await _held_pairs_for_badges(
        service,
        user_id=user.id,
        include_paper=include_paper,
        paper_sources=_parse_paper_sources(paper_sources),
    )
    resolver = await build_relation_resolver(db, user_id=user.id, held_pairs=held_pairs)
    return await build_signals(db=db, resolver=resolver, tab=tab, limit=limit)


@router.get("/calendar")
async def get_calendar(
    user: Annotated[Any, Depends(get_authenticated_user)],
    service: Annotated[InvestHomeService, Depends(get_invest_home_service)],
    db: Annotated[AsyncSession, Depends(get_db)],
    from_date: date = Query(...),
    to_date: date = Query(...),
    tab: CalendarTab = Query("all"),
    include_paper: Annotated[bool, Query(alias="includePaper")] = False,
    paper_sources: Annotated[str | None, Query(alias="paperSources")] = None,
) -> CalendarResponse:
    # ROB-1310: calendar only needs held-symbol keys. Avoid building the full
    # home projection; Toss uses the shared portfolio snapshot and the manual
    # source remains a read-only DB lookup. includePaper remains explicit.
    try:
        held_pairs = await service.get_held_pairs(
            user_id=user.id,
            include_paper=include_paper,
            paper_sources=_parse_paper_sources(paper_sources),
        )
    except PortfolioSnapshotUnavailableError as exc:
        raise HTTPException(
            status_code=503,
            detail={
                "error_code": exc.error_code,
                "source": "portfolio_snapshot",
                "unavailable_reason": exc.reason,
                "manual_pairs_available": bool(exc.manual_pairs),
            },
        ) from exc
    resolver = await build_relation_resolver(db, user_id=user.id, held_pairs=held_pairs)
    return await build_calendar(
        db=db,
        resolver=resolver,
        from_date=from_date,
        to_date=to_date,
        tab=tab,
    )


@router.get("/calendar/weekly-summary")
async def get_calendar_weekly_summary(
    user: Annotated[Any, Depends(get_authenticated_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    week_start: date = Query(...),
) -> WeeklySummaryResponse:
    return await build_weekly_summary(db=db, week_start=week_start)


@router.get("/feed/news")
async def get_feed_news(
    user: Annotated[Any, Depends(get_authenticated_user)],
    service: Annotated[InvestHomeService, Depends(get_invest_home_service)],
    db: Annotated[AsyncSession, Depends(get_db)],
    tab: FeedTab = Query("top"),
    limit: int = Query(30, ge=1, le=100),
    cursor: str | None = Query(None),
    include_quotes: Annotated[bool, Query(alias="includeQuotes")] = False,
    topic: FeedTopic | None = Query(None),
    include_paper: Annotated[bool, Query(alias="includePaper")] = False,
    paper_sources: Annotated[str | None, Query(alias="paperSources")] = None,
) -> FeedNewsResponse:
    held_pairs = await _held_pairs_for_badges(
        service,
        user_id=user.id,
        include_paper=include_paper,
        paper_sources=_parse_paper_sources(paper_sources),
    )
    resolver = await build_relation_resolver(db, user_id=user.id, held_pairs=held_pairs)
    return await build_feed_news(
        db=db,
        resolver=resolver,
        tab=tab,
        limit=limit,
        cursor=cursor,
        include_quotes=include_quotes,
        topic=topic,
    )


@router.get("/feed/research")
async def get_feed_research(
    user: Annotated[Any, Depends(get_authenticated_user)],
    service: Annotated[InvestHomeService, Depends(get_invest_home_service)],
    db: Annotated[AsyncSession, Depends(get_db)],
    tab: FeedResearchTab = Query("top"),
    limit: int = Query(30, ge=1, le=100),
    cursor: str | None = Query(None),
    source: str | None = Query(None),
    symbol: str | None = Query(None),
    analyst: str | None = Query(None),
    category: str | None = Query(None),
    query: str | None = Query(None),
    from_date: date | None = Query(None, alias="fromDate"),
    to_date: date | None = Query(None, alias="toDate"),
    include_paper: Annotated[bool, Query(alias="includePaper")] = False,
    paper_sources: Annotated[str | None, Query(alias="paperSources")] = None,
) -> FeedResearchResponse:
    if from_date and to_date and from_date > to_date:
        raise HTTPException(status_code=400, detail="fromDate must be <= toDate")
    held_pairs = await _held_pairs_for_badges(
        service,
        user_id=user.id,
        include_paper=include_paper,
        paper_sources=_parse_paper_sources(paper_sources),
    )
    resolver = await build_relation_resolver(db, user_id=user.id, held_pairs=held_pairs)
    try:
        return await build_feed_research(
            db=db,
            resolver=resolver,
            tab=tab,
            limit=limit,
            cursor_str=cursor,
            filters=FeedResearchFilters(
                source=source,
                symbol=symbol,
                analyst=analyst,
                category=category,
                query=query,
                from_date=from_date,
                to_date=to_date,
            ),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/screener/presets")
async def get_screener_presets_endpoint(
    user: Annotated[Any, Depends(get_authenticated_user)],
    market: Literal["kr", "us", "crypto"] = Query("kr"),
) -> ScreenerPresetsResponse:
    return build_screener_presets(market=market)


@router.get("/screener/results")
async def get_screener_results_endpoint(
    user: Annotated[Any, Depends(get_authenticated_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    service: Annotated[InvestHomeService, Depends(get_invest_home_service)],
    screening_service: Annotated[Any, Depends(get_screener_service_dep)],
    preset: str = Query(..., min_length=1),
    market: Literal["kr", "us", "crypto"] = Query("kr"),
    include_paper: Annotated[bool, Query(alias="includePaper")] = False,
    paper_sources: Annotated[str | None, Query(alias="paperSources")] = None,
) -> ScreenerResultsResponse:
    held_pairs = await _held_pairs_for_badges(
        service,
        user_id=user.id,
        include_paper=include_paper,
        paper_sources=_parse_paper_sources(paper_sources),
    )
    resolver = await build_relation_resolver(db, user_id=user.id, held_pairs=held_pairs)
    return await build_screener_results(
        preset_id=preset,
        screening_service=screening_service,
        resolver=resolver,
        market=market,
        session=db,
    )


@router.get("/screener/snapshots/coverage")
async def screener_snapshots_coverage(
    db: Annotated[AsyncSession, Depends(get_db)],
    market: Literal["kr", "us", "crypto"] = Query("kr"),
) -> dict:
    """Read-only coverage summary for invest_screener_snapshots (ROB-170)."""
    report = await build_coverage(db, market=market)
    return {
        "market": report.market,
        "asOf": report.asOf.isoformat(),
        "totalSymbolsInUniverse": report.totalSymbolsInUniverse,
        "snapshotsCoveringToday": report.snapshotsCoveringToday,
        "snapshotsStale": report.snapshotsStale,
        "snapshotsMissing": report.snapshotsMissing,
        "lastComputedAt": report.lastComputedAt.isoformat()
        if report.lastComputedAt
        else None,
        "dataState": report.dataState,
    }


@router.get("/momentum/events", response_model=MomentumEventsResponse)
async def get_momentum_events(
    db: Annotated[AsyncSession, Depends(get_db)],
    market: Literal["kr", "us", "crypto"] = Query("kr"),
    snapshot_date: Annotated[date | None, Query(alias="date")] = None,
    surface: str | None = Query(None),
    order_type: Annotated[str | None, Query(alias="orderType")] = None,
    trade_type: Annotated[str | None, Query(alias="tradeType")] = None,
    limit: int = Query(50, ge=1, le=100),
) -> MomentumEventsResponse:
    """Read-only persisted Naver momentum snapshots; never fetches Naver on request."""
    if market != "kr":
        return MomentumEventsResponse(
            market=market,
            data_state="unsupported",
            empty_reason="naver_stock_supports_kr_only",
            items=[],
        )
    rows = await InvestMomentumEventSnapshotsRepository(db).list_momentum_events(
        trading_date=snapshot_date,
        surface=surface,
        order_type=order_type,
        trade_type=trade_type,
        limit=limit,
    )
    return MomentumEventsResponse(
        market="kr",
        data_state="fresh" if rows else "missing",
        empty_reason=None if rows else "no_naver_momentum_snapshots",
        items=[MomentumEventItem.model_validate(row) for row in rows],
    )


@router.get("/momentum/candidates", response_model=MomentumCandidatesResponse)
async def get_momentum_candidates(
    db: Annotated[AsyncSession, Depends(get_db)],
    market: Literal["kr", "us", "crypto"] = Query("kr"),
    snapshot_date: Annotated[date | None, Query(alias="date")] = None,
    limit: int = Query(20, ge=1, le=50),
) -> MomentumCandidatesResponse:
    """Read-only early-catch candidates scored from persisted Naver momentum snapshots."""
    if market != "kr":
        return MomentumCandidatesResponse(
            market=market,
            data_state="unsupported",
            empty_reason="naver_stock_supports_kr_only",
            items=[],
        )
    rows = await InvestMomentumEventSnapshotsRepository(db).list_candidate_signals(
        trading_date=snapshot_date,
        limit=limit,
    )
    return MomentumCandidatesResponse(
        market="kr",
        data_state="fresh" if rows else "missing",
        empty_reason=None if rows else "no_naver_momentum_snapshots",
        items=[MomentumCandidateItem.model_validate(row) for row in rows],
    )


@router.get("/momentum/themes", response_model=ThemeEventsResponse)
async def get_momentum_themes(
    db: Annotated[AsyncSession, Depends(get_db)],
    market: Literal["kr", "us", "crypto"] = Query("kr"),
    snapshot_date: Annotated[date | None, Query(alias="date")] = None,
    event_kind: Annotated[
        Literal["theme", "upjong"] | None, Query(alias="eventKind")
    ] = None,
    sort_type: Annotated[str | None, Query(alias="sortType")] = None,
    limit: int = Query(50, ge=1, le=100),
) -> ThemeEventsResponse:
    """Read-only persisted Naver theme/upjong snapshots; never fetches Naver on request."""
    if market != "kr":
        return ThemeEventsResponse(
            market=market,
            data_state="unsupported",
            empty_reason="naver_stock_supports_kr_only",
            items=[],
        )
    rows = await InvestMomentumEventSnapshotsRepository(db).list_theme_events(
        trading_date=snapshot_date,
        event_kind=event_kind,
        sort_type=sort_type,
        limit=limit,
    )
    return ThemeEventsResponse(
        market="kr",
        data_state="fresh" if rows else "missing",
        empty_reason=None if rows else "no_naver_theme_snapshots",
        items=[ThemeEventItem.model_validate(row) for row in rows],
    )


@router.get("/momentum/coverage", response_model=MomentumCoverageResponse)
async def momentum_coverage(
    db: Annotated[AsyncSession, Depends(get_db)],
    market: Literal["kr", "us", "crypto"] = Query("kr"),
    as_of: Annotated[date | None, Query(alias="asOf")] = None,
) -> MomentumCoverageResponse:
    """Read-only coverage summary for Naver momentum/theme snapshots (ROB-222)."""
    report = await build_momentum_coverage(db, market=market, as_of=as_of)
    return MomentumCoverageResponse(
        market=report.market,
        as_of=report.asOf,
        momentum_events=report.momentumEvents,
        theme_events=report.themeEvents,
        last_momentum_snapshot_at=report.lastMomentumSnapshotAt,
        last_theme_snapshot_at=report.lastThemeSnapshotAt,
        data_state=report.dataState,
        empty_reason=report.emptyReason,
    )
