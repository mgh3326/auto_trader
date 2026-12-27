import logging
import re
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path
from typing import Any

import taskiq_fastapi
from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from starlette.responses import Response
from starlette.types import ASGIApp

from app.auth.admin_router import router as admin_router
from app.auth.router import router as auth_router
from app.auth.web_router import limiter
from app.auth.web_router import router as web_auth_router
from app.core.config import settings
from app.core.logging_config import configure_dependency_log_levels
from app.core.taskiq_broker import broker
from app.middleware.auth import AuthMiddleware
from app.middleware.csrf import TemplateFormCSRFMiddleware
from app.middleware.invest_timing import InvestTimingMiddleware
from app.monitoring.request_trace import RequestTraceMiddleware
from app.monitoring.sentry import capture_exception, init_sentry
from app.monitoring.trade_notifier.runtime import (
    configure_trade_notifier_from_settings,
    shutdown_trade_notifier,
)
from app.routers import (
    agent_callback,
    alpaca_paper_ledger,
    benchmarks,
    benzinga_pro_ingest,
    candidate_discovery,
    candidate_scoring,
    collection_status,
    crypto_market_temperature,
    deprecated_pages,
    execution_ledger_ingest,
    health,
    invest_api,
    invest_app_spa,
    invest_artifacts,
    invest_buy_plan,
    invest_fills,
    invest_forecasts,
    invest_funding,
    invest_loss_cut_approvals,
    invest_manual_cash,
    invest_open_orders,
    invest_protected_positions,
    invest_retrospectives,
    invest_scalping,
    invest_session_context,
    invest_watches,
    invest_web_spa,
    investment_dimension_reports,
    investment_reports,
    investment_snapshots,
    investment_stage_runs,
    kospi200,
    kr_market_temperature,
    kr_on_demand,
    kr_screener,
    kr_signals,
    kr_swing,
    level_plans,
    market_calendar,
    market_events,
    market_snapshot,
    mock_auto_read_model,
    news_analysis,
    news_issues,
    news_radar,
    news_relevance,
    order_approvals_board,
    order_drafts,
    order_estimation,
    order_previews,
    order_requests,
    portfolio_actions,
    preopen,
    research_latest_context,
    research_market_context,
    research_minutes_ingest,
    research_minutes_latest,
    research_pipeline,
    research_reports,
    research_retrospective,
    research_run_decision_sessions,
    retro_v1,
    screener,
    strategy_events,
    strategy_registry,
    symbol_settings,
    technical_rating,
    telegram_callback,
    test,
    trade_journals,
    trader_page,
    trader_spa,
    trading_holdings,
    tradingview_alerts,
    upbit_market_snapshot,
    user_defaults,
    websocket,
)
from app.services.brokers.binance.live_fills import (
    ingest_router as binance_live_fills_ingest,
)
from app.services.brokers.toss.market_calendar import (
    get_toss_market_calendar,
)
from app.services.error_serialization import (
    domain_error_status_code,
    is_domain_error,
    serialize_domain_error,
)
from app.services.order_proposals.callback_inbox.ingress import (
    shutdown_callback_enqueue_tasks,
)
from app.services.research_candles.us_day_calendar import (
    register_us_calendar_reader,
)

logger = logging.getLogger(__name__)


def _typed_rate_limit_exceeded_handler(request: Request, exc: Exception) -> Response:
    if isinstance(exc, RateLimitExceeded):
        return _rate_limit_exceeded_handler(request, exc)
    return JSONResponse(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        content={"detail": "Rate limit exceeded"},
    )


def configure_logging() -> None:
    """Configure logging based on settings."""
    log_level = getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO)
    logging.basicConfig(
        level=log_level,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )
    configure_dependency_log_levels()
    # uvicorn 로거도 동일 레벨로 설정
    logging.getLogger("uvicorn").setLevel(log_level)
    logging.getLogger("uvicorn.access").setLevel(log_level)


async def _read_toss_us_calendar(day: date) -> Any | None:
    return await get_toss_market_calendar("us", day)


class RequestTracedFastAPI(FastAPI):
    def build_middleware_stack(self) -> ASGIApp:
        # Starlette's outer error handler can choose the final HTTP status.
        return RequestTraceMiddleware(super().build_middleware_stack())


def create_app() -> FastAPI:
    """Create and configure FastAPI application."""
    configure_logging()
    # hk 7044: the research-minutes ingest reads the Toss US calendar only through
    # this registered reader, so the router never imports the Toss brokers package.
    register_us_calendar_reader(_read_toss_us_calendar)
    init_sentry(
        service_name="auto-trader-api",
        enable_fastapi=True,
        enable_sqlalchemy=True,
        enable_httpx=True,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        """Handle startup/shutdown lifecycle without deprecated hooks."""
        if not broker.is_worker_process:
            await broker.startup()

        await setup_monitoring()

        try:
            yield
        finally:
            runner = getattr(app.state, "toss_fill_booking", None)
            if runner is not None:
                await runner.close()
            await cleanup_monitoring()
            if not broker.is_worker_process:
                # R33: an enqueue timeout can leave a cancellation-resistant
                # producer alive. Ask it to stop and give cooperative tasks a
                # bounded reap window before tearing down the TaskIQ broker.
                await shutdown_callback_enqueue_tasks()
                await broker.shutdown()

    app = RequestTracedFastAPI(
        title="KIS Auto Screener",
        version="0.2.0",
        lifespan=lifespan,
        docs_url="/docs" if settings.DOCS_ENABLED else None,
        redoc_url="/redoc" if settings.DOCS_ENABLED else None,
        openapi_url="/openapi.json" if settings.DOCS_ENABLED else None,
    )
    static_dir = Path(__file__).resolve().parent / "static"
    app.mount("/static", StaticFiles(directory=static_dir), name="static")

    # Add slowapi state for rate limiting
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, _typed_rate_limit_exceeded_handler)

    # Add global exception handler for detailed error logging
    @app.exception_handler(Exception)
    async def global_exception_handler(request: Request, exc: Exception):
        """Log all unhandled exceptions with full traceback"""
        capture_exception(
            exc,
            path=request.url.path,
            method=request.method,
            client=request.client.host if request.client else None,
        )
        logger.error(
            f"Unhandled exception on {request.method} {request.url.path}: {str(exc)}",
            exc_info=True,
            extra={
                "method": request.method,
                "url": str(request.url),
                "client": request.client.host if request.client else None,
            },
        )

        if is_domain_error(exc):
            return JSONResponse(
                status_code=domain_error_status_code(exc),
                content=serialize_domain_error(exc),
            )

        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={"detail": str(exc)},
        )

    # Include routers
    app.include_router(auth_router)
    app.include_router(web_auth_router)
    app.include_router(admin_router)
    app.include_router(screener.router)
    app.include_router(health.router)
    app.include_router(news_analysis.router)
    app.include_router(agent_callback.router)
    app.include_router(user_defaults.router)
    app.include_router(order_estimation.router)
    app.include_router(order_previews.router)
    app.include_router(investment_reports.router)
    app.include_router(retro_v1.router)
    app.include_router(trading_holdings.router)
    app.include_router(news_relevance.router)
    app.include_router(investment_stage_runs.router)
    app.include_router(investment_dimension_reports.router)
    # ROB-269 Phase 2 — flag-gated. Default off keeps the router fully absent
    # so unauthenticated probes return 404 at FastAPI's routing layer.
    if settings.INVESTMENT_SNAPSHOTS_MCP_ENABLED:
        app.include_router(investment_snapshots.router)
    app.include_router(symbol_settings.router)
    app.include_router(deprecated_pages.router)
    app.include_router(invest_api.router)
    # The loss-cut endpoints remain individually flag-gated.  The same router
    # now also hosts authenticated order-proposal approval cards, which must be
    # available independently of the older B0/B1 evidence flags.
    app.include_router(invest_loss_cut_approvals.router)
    app.include_router(invest_scalping.router)
    app.include_router(invest_fills.router)
    app.include_router(invest_open_orders.router)
    app.include_router(invest_watches.router)
    app.include_router(invest_buy_plan.router)
    app.include_router(invest_retrospectives.router)
    app.include_router(invest_forecasts.router)
    app.include_router(invest_funding.router)
    app.include_router(invest_manual_cash.router)
    app.include_router(invest_protected_positions.router)
    app.include_router(invest_artifacts.router)
    app.include_router(invest_session_context.router)
    app.include_router(invest_app_spa.router)
    app.include_router(invest_web_spa.router)
    app.include_router(trader_page.router)
    app.include_router(trader_spa.router)
    app.include_router(trade_journals.router)
    app.include_router(research_retrospective.router)
    app.include_router(research_pipeline.router)
    app.include_router(portfolio_actions.router)
    app.include_router(candidate_discovery.router)
    app.include_router(research_run_decision_sessions.router)
    app.include_router(preopen.router)
    app.include_router(news_radar.router)
    app.include_router(news_issues.router)
    app.include_router(alpaca_paper_ledger.router)
    app.include_router(execution_ledger_ingest.router)
    app.include_router(binance_live_fills_ingest.router)
    # hk 6343 — research minute-bar ingest + target read. Always mounted; the
    # AuthMiddleware gate answers 404 (DB untouched) unless
    # RESEARCH_MINUTES_INGEST_ENABLED is exactly true.
    app.include_router(candidate_scoring.router)
    app.include_router(kr_market_temperature.router)
    app.include_router(crypto_market_temperature.router)
    app.include_router(kr_on_demand.router)
    app.include_router(kr_screener.router)
    app.include_router(technical_rating.router)
    app.include_router(kr_signals.router)
    app.include_router(benchmarks.router)
    app.include_router(kr_swing.router)
    app.include_router(research_minutes_ingest.router)
    app.include_router(research_minutes_latest.router)
    app.include_router(collection_status.router)
    app.include_router(research_latest_context.router)
    app.include_router(research_market_context.router)
    app.include_router(market_snapshot.router)
    app.include_router(upbit_market_snapshot.router)
    # hk 7464 — read-only level plans for fillwire. Always mounted; the
    # AuthMiddleware gate answers 404 (DB untouched) unless
    # LEVEL_PLANS_ENABLED is exactly true.
    app.include_router(level_plans.router)
    app.include_router(strategy_registry.router)
    app.include_router(order_approvals_board.router)
    app.include_router(order_requests.router)
    app.include_router(order_drafts.router)
    app.include_router(tradingview_alerts.router)
    app.include_router(benzinga_pro_ingest.router)
    app.include_router(market_calendar.router)
    app.include_router(market_events.router)
    app.include_router(mock_auto_read_model.router)
    app.include_router(research_reports.router)
    app.include_router(strategy_events.router)
    app.include_router(kospi200.router)
    # ROB-816 PR 2 — flag-gated, same rationale as investment_snapshots
    # above. The PRIMARY rejection layer for unauthenticated probes against
    # the Telegram webhook path prefix is AuthMiddleware's
    # TELEGRAM_CALLBACK_PATH_PREFIX branch (app/middleware/auth.py), which
    # fires on the path prefix alone and fails closed (403 when the shared
    # token isn't configured, 401 on a wrong token) independent of this flag
    # -- middleware runs before routing, so that branch fires whether or not
    # the router below is mounted. Keeping the router itself absent when the
    # flag is off is a secondary, defense-in-depth layer (a 404 at FastAPI's
    # routing layer if middleware were ever bypassed/misconfigured), not the
    # reason probes are rejected today.
    if settings.ORDER_PROPOSALS_TELEGRAM_ENABLED:
        app.include_router(telegram_callback.router)
    app.include_router(websocket.router)
    if settings.EXPOSE_MONITORING_TEST_ROUTES:
        app.include_router(test.router)
    else:
        logger.debug("Monitoring test routes are disabled")

    # Add middlewares (order matters: last added = first executed)
    app.add_middleware(AuthMiddleware)
    app.add_middleware(
        TemplateFormCSRFMiddleware,
        secret=settings.SECRET_KEY,
        exempt_urls=[
            re.compile(r"^/api/"),
            re.compile(r"^/auth/"),
            re.compile(r"^/admin/"),
            re.compile(r"^/openclaw/"),
            re.compile(r"^/agent/"),
            re.compile(r"^/ws/"),
            re.compile(r"^/kis/"),
            re.compile(r"^/upbit/"),
            re.compile(r"^/screener/"),
            re.compile(r"^/analysis/"),
            re.compile(r"^/portfolio/"),
            re.compile(r"^/news/"),
            re.compile(r"^/stock/"),
            re.compile(r"^/symbol/"),
            re.compile(r"^/trading/"),
            re.compile(r"^/trade-journals/"),
            re.compile(r"^/kospi200/"),
            *deprecated_pages.legacy_exempt_url_patterns(),
        ],
    )
    # Last-added middleware executes first.  Keep timing outside auth/CSRF so
    # an authenticated API request includes their fixed overhead too.
    app.add_middleware(InvestTimingMiddleware)

    taskiq_fastapi.init(broker, "app.main:api")

    return app


async def setup_monitoring() -> None:
    """Initialize monitoring services.

    Includes:
    - Discord webhook trade notifier (primary)
    - Telegram trade notifier (fallback)
    """
    configure_trade_notifier_from_settings(log_context="Trade notifier")


async def cleanup_monitoring() -> None:
    """Cleanup monitoring resources."""
    # Shutdown trade notifier
    try:
        await shutdown_trade_notifier(log_context="Trade notifier")
    except Exception as e:
        logger.error(f"Error during trade notifier shutdown: {e}", exc_info=True)

    # Close KRX session
    try:
        from app.services.krx import _krx_session

        await _krx_session.close()
        logger.info("KRX session cleanup complete")
    except Exception as e:
        logger.error(f"Error during KRX session cleanup: {e}", exc_info=True)

    # Close KIS HTTP client
    try:
        from app.services.brokers.kis.client import kis

        await kis.close()
        logger.info("KIS client cleanup complete")
    except Exception as e:
        logger.error(f"Error during KIS client cleanup: {e}", exc_info=True)


# Create app instance
api = create_app()
app = api
