"""Authentication middleware for protecting web routes."""

import hmac
import json
import os
import re
from contextlib import AbstractAsyncContextManager
from typing import ClassVar, cast

from fastapi import Request
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession
from starlette._utils import get_route_path
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from app.auth.web_router import get_current_user_from_session
from app.core.config import settings
from app.core.db import AsyncSessionLocal
from app.routers.deprecated_pages import LEGACY_PREFIXES
from app.routers.retro_v1 import OPERATIONS, PREFIX, error


class AuthMiddleware:
    """
    Middleware to protect web routes requiring authentication.

    Public routes (no authentication required):
    - /web-auth/* (login, register, logout)
    - /auth/* (API authentication endpoints)
    - /static/* (runtime CSS/font assets)
    - /health
    - /docs, /redoc, /openapi.json (only if DOCS_ENABLED=True)

    All other routes require authentication unless explicitly whitelisted.
    """

    # Base public paths (always accessible)
    BASE_PUBLIC_PATHS: ClassVar[list[str]] = [
        "/web-auth/login",
        "/web-auth/register",
        "/web-auth/logout",
        "/auth/",
        "/static/",
        "/health",
    ]

    # Documentation paths (conditionally accessible)
    DOCS_PATHS: ClassVar[list[str]] = [
        "/docs",
        "/redoc",
        "/openapi.json",
    ]

    # Public API paths (explicit whitelist)
    PUBLIC_API_PATHS: ClassVar[list[str]] = [
        "/api/v1/agent/callback",
        # Retired callback alias: allow the missing router to return 404 instead
        # of masking removal behind auth middleware.
        "/api/v1/openclaw/callback",
        "/api/screener/callback",
    ]
    NEWS_INGESTOR_BULK_INGEST_PATH: ClassVar[str] = "/api/v1/news/ingest/bulk"
    RESEARCH_REPORTS_BULK_INGEST_PATH: ClassVar[str] = (
        "/trading/api/research-reports/ingest/bulk"
    )
    NEWS_RELEVANCE_PATH_PREFIX: ClassVar[str] = "/trading/api/news-relevance/"
    EXECUTION_LEDGER_INGEST_PATH_PREFIX: ClassVar[str] = (
        "/trading/api/execution-ledger/"
    )
    RESEARCH_MINUTES_INGEST_PATH_PREFIX: ClassVar[str] = (
        "/trading/api/research-minutes/"
    )
    LEVEL_PLANS_PATH_PREFIX: ClassVar[str] = "/trading/api/level-plans"
    STRATEGY_REGISTRY_READ_PATH: ClassVar[str] = "/trading/api/strategy-registry/config"
    STRATEGY_LIST_PATH: ClassVar[str] = "/trading/api/strategy-registry/strategies"
    ORDER_APPROVAL_BOARD_PATH_PREFIX: ClassVar[str] = "/trading/api/order-approvals"
    ORDER_REQUESTS_PATH_PREFIX: ClassVar[str] = "/trading/api/order-requests"
    ORDER_DRAFTS_PATH_PREFIX: ClassVar[str] = "/trading/api/order-drafts"
    BINANCE_SPOT_PILOT_PATH_PREFIX: ClassVar[str] = "/trading/api/binance-spot-pilot"
    TRADINGVIEW_ALERT_INGEST_PATH: ClassVar[str] = "/trading/api/tradingview/alerts"
    TRADINGVIEW_ALERT_MAX_BODY_BYTES: ClassVar[int] = 4096
    TELEGRAM_CALLBACK_PATH_PREFIX: ClassVar[str] = "/trading/api/telegram/"
    LEGACY_DEPRECATED_PREFIXES: ClassVar[tuple[str, ...]] = LEGACY_PREFIXES

    def __init__(self, app: ASGIApp):
        """Initialize middleware with dynamic public paths."""
        self.app = app
        # Build public paths list based on DOCS_ENABLED setting
        self.public_paths = self.BASE_PUBLIC_PATHS.copy()
        if settings.DOCS_ENABLED:
            self.public_paths.extend(self.DOCS_PATHS)
        # Build API public paths list from settings override
        self.public_api_paths = self.PUBLIC_API_PATHS.copy()
        if settings.PUBLIC_API_PATHS:
            self.public_api_paths.extend(settings.PUBLIC_API_PATHS)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """ASGI middleware call handler."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive=receive)
        # Decide on the routed path, not ``request.url.path``: Starlette builds
        # that URL from ``host_header + path``, so a crafted ``Host`` (e.g.
        # ``x/auth/?``) can make it look like a public path while routing still
        # reaches the real one (hk 6343 review). ``scope["path"]`` is what the
        # router matches.
        path = scope.get("path") or request.url.path

        # TradingView sends a JSON body and cannot attach a custom auth header.
        # Authenticate the bounded body here, before FastAPI dependencies (and
        # therefore before a database session) are entered.
        if path == self.TRADINGVIEW_ALERT_INGEST_PATH:
            if settings.TRADINGVIEW_ALERT_INGEST_ENABLED != "true":
                response = JSONResponse(
                    status_code=404, content={"detail": "Not Found"}
                )
                await response(scope, receive, send)
                return
            expected_token = settings.TRADINGVIEW_ALERT_INGEST_TOKEN
            if not expected_token:
                response = JSONResponse(
                    status_code=403,
                    content={"detail": "TradingView alert ingest token not configured"},
                )
                await response(scope, receive, send)
                return
            raw_length = request.headers.get("content-length")
            if raw_length is not None:
                try:
                    if int(raw_length) > self.TRADINGVIEW_ALERT_MAX_BODY_BYTES:
                        response = JSONResponse(
                            status_code=413,
                            content={"detail": "Request body too large"},
                        )
                        await response(scope, receive, send)
                        return
                except ValueError:
                    response = JSONResponse(
                        status_code=400,
                        content={"detail": "Invalid content length"},
                    )
                    await response(scope, receive, send)
                    return
            chunks: list[bytes] = []
            size = 0
            async for chunk in request.stream():
                size += len(chunk)
                if size > self.TRADINGVIEW_ALERT_MAX_BODY_BYTES:
                    response = JSONResponse(
                        status_code=413,
                        content={"detail": "Request body too large"},
                    )
                    await response(scope, receive, send)
                    return
                chunks.append(chunk)
            body = b"".join(chunks)
            try:
                payload = json.loads(body)
            except (UnicodeDecodeError, json.JSONDecodeError, RecursionError):
                response = JSONResponse(
                    status_code=401,
                    content={"detail": "Invalid TradingView alert token"},
                )
                await response(scope, receive, send)
                return
            supplied_token = payload.get("token") if type(payload) is dict else None
            try:
                supplied_bytes = (
                    supplied_token.encode("utf-8")
                    if type(supplied_token) is str
                    else b""
                )
                expected_bytes = expected_token.encode("utf-8")
            except UnicodeEncodeError:
                supplied_bytes, expected_bytes = b"", b"invalid-token-config"
            if not hmac.compare_digest(supplied_bytes, expected_bytes):
                response = JSONResponse(
                    status_code=401,
                    content={"detail": "Invalid TradingView alert token"},
                )
                await response(scope, receive, send)
                return

            replayed = False

            async def replay_body() -> dict[str, object]:
                nonlocal replayed
                if not replayed:
                    replayed = True
                    return {"type": "http.request", "body": body, "more_body": False}
                return await receive()

            await self.app(scope, replay_body, send)
            return
        is_api_request = self._is_api_request_path(path)

        # Handle authentication logic and determine if we should short-circuit
        response = await self._maybe_authenticate(request, scope, is_api_request)
        if response is not None:
            await response(scope, receive, send)
            return

        await self.app(scope, receive, send)

    def _is_public_path(self, path: str) -> bool:
        """Check if path is in public (non-authenticated) list."""
        return any(path.startswith(public_path) for public_path in self.public_paths)

    def _is_public_api_path(self, path: str) -> bool:
        """Check if API path is explicitly public."""
        return any(
            path.startswith(public_api_path)
            for public_api_path in self.public_api_paths
        )

    def _is_legacy_deprecated_path(self, path: str) -> bool:
        """Check if path is under deprecated legacy prefixes."""
        return any(
            path.startswith(legacy_prefix)
            for legacy_prefix in self.LEGACY_DEPRECATED_PREFIXES
        )

    @staticmethod
    async def _load_user(request: Request):
        session_manager = cast(
            AbstractAsyncContextManager[AsyncSession],
            cast(object, AsyncSessionLocal()),
        )
        async with session_manager as db:
            return await get_current_user_from_session(request, db)

    @staticmethod
    def _is_api_request_path(path: str) -> bool:
        """Treat both '/api/*' and '*/api/*' paths as API requests."""
        return path.startswith("/api/") or "/api/" in path or path.endswith("/api")

    @staticmethod
    def _refuse_strategy_approval(request: Request) -> JSONResponse | None:
        expected = settings.STRATEGY_APPROVAL_TOKEN
        allowed = {
            email.strip()
            for email in settings.STRATEGY_APPROVAL_OPERATOR_EMAILS.split(",")
            # The same shape review.strategy_approvals accepts.
            if re.fullmatch(r"[^\s@]+@[^\s@]+", email.strip())
        }
        if (
            settings.STRATEGY_APPROVAL_ENABLED is not True
            or not expected.strip()
            # A shared value would let a read-only credential approve.
            or expected == settings.STRATEGY_REGISTRY_READ_TOKEN
            or not allowed
        ):
            return JSONResponse(
                status_code=403, content={"detail": "Strategy approval not configured"}
            )
        supplied = request.headers.get("X-Strategy-Approval-Token", "")
        if not hmac.compare_digest(supplied.encode("latin-1"), expected.encode()):
            return JSONResponse(
                status_code=401, content={"detail": "Invalid strategy approval token"}
            )
        emails = request.headers.getlist("X-Operator-Email")
        if len(emails) != 1 or emails[0] not in allowed:
            return JSONResponse(
                status_code=403, content={"detail": "Operator not allowed"}
            )
        return None

    @staticmethod
    def _refuse_order_approval_board(request: Request) -> JSONResponse | None:
        """hk 8469 board approval gate: before any database access."""
        if settings.ORDER_APPROVAL_BOARD_ENABLED is not True:
            return JSONResponse(status_code=404, content={"detail": "Not Found"})
        return AuthMiddleware._refuse_board_operator(request)

    @staticmethod
    def _refuse_order_requests(request: Request) -> JSONResponse | None:
        """hk 8471 order request gate: before any database access."""
        if settings.ORDER_REQUESTS_ENABLED is not True:
            return JSONResponse(status_code=404, content={"detail": "Not Found"})
        return AuthMiddleware._refuse_board_operator(request)

    @staticmethod
    def _refuse_order_drafts(request: Request) -> JSONResponse | None:
        """hk 8543 order draft read gate: before any database access."""
        if settings.ORDER_DRAFTS_ENABLED is not True:
            return JSONResponse(status_code=404, content={"detail": "Not Found"})
        return AuthMiddleware._refuse_board_operator(request)

    @staticmethod
    def _refuse_board_operator(request: Request) -> JSONResponse | None:
        """The board credential: its own token and one allowlisted operator."""
        expected = settings.ORDER_APPROVAL_BOARD_TOKEN
        allowed = {
            email.strip()
            for email in settings.ORDER_APPROVAL_OPERATOR_EMAILS.split(",")
            if re.fullmatch(r"[^\s@]+@[^\s@]+", email.strip())
        }
        # The board token must differ from every other configured token so no
        # other credential can approve an order.
        other_tokens: set[str] = set()
        for name in type(settings).model_fields:
            if not name.upper().endswith("TOKEN"):
                continue
            if name == "ORDER_APPROVAL_BOARD_TOKEN":
                continue
            value = getattr(settings, name, None)
            if isinstance(value, SecretStr):
                value = value.get_secret_value()
            if isinstance(value, str) and value:
                other_tokens.add(value)
        if not expected.strip() or expected in other_tokens or not allowed:
            return JSONResponse(
                status_code=403,
                content={"detail": "Order approval board not configured"},
            )
        supplied = request.headers.get("X-Order-Approval-Token", "")
        if not hmac.compare_digest(
            supplied.encode("utf-8", "surrogateescape"),
            expected.encode("utf-8", "surrogateescape"),
        ):
            return JSONResponse(
                status_code=401, content={"detail": "Invalid order approval token"}
            )
        emails = request.headers.getlist("X-Operator-Email")
        if len(emails) != 1 or emails[0] not in allowed:
            return JSONResponse(
                status_code=403, content={"detail": "Operator not allowed"}
            )
        return None

    @staticmethod
    def _refuse_binance_spot_pilot(request: Request) -> JSONResponse | None:
        """Authenticate the origin without a session or database lookup."""
        if os.environ.get("BINANCE_SPOT_LIVE_PILOT_ENABLED") != "true":
            return JSONResponse(status_code=404, content={"detail": "Not Found"})
        machine = request.headers.getlist("X-Binance-Spot-Pilot-Fillwire-Token")
        board = request.headers.getlist("X-Order-Approval-Token")
        if len(machine) > 1 or len(board) > 1 or (machine and board):
            return JSONResponse(
                status_code=401, content={"detail": "Invalid pilot credential"}
            )
        if machine:
            expected = settings.BINANCE_SPOT_PILOT_FILLWIRE_TOKEN
            other_tokens: set[str] = set()
            for name in type(settings).model_fields:
                if (
                    not name.upper().endswith("TOKEN")
                    or name == "BINANCE_SPOT_PILOT_FILLWIRE_TOKEN"
                ):
                    continue
                value = getattr(settings, name, None)
                if isinstance(value, SecretStr):
                    value = value.get_secret_value()
                if isinstance(value, str) and value:
                    other_tokens.add(value)
            if not expected.strip() or expected in other_tokens:
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Pilot credential not configured"},
                )
            if not hmac.compare_digest(
                machine[0].encode("utf-8", "surrogateescape"),
                expected.encode("utf-8", "surrogateescape"),
            ):
                return JSONResponse(
                    status_code=401, content={"detail": "Invalid pilot credential"}
                )
            request.scope.setdefault("state", {})["binance_spot_pilot_origin"] = (
                "fillwire"
            )
            return None
        refusal = AuthMiddleware._refuse_board_operator(request)
        if refusal is not None:
            return refusal
        request.scope.setdefault("state", {})["binance_spot_pilot_origin"] = "board"
        return None

    async def _maybe_authenticate(
        self, request: Request, scope: Scope, is_api_request: bool
    ) -> JSONResponse | RedirectResponse | None:
        """
        Check authentication and return a response if access is denied.
        Returns None if request should continue to the downstream app.
        """
        # Routed path, not the Host-derived ``request.url.path`` — see __call__.
        path = scope.get("path") or request.url.path

        route_path = get_route_path(scope)
        # These routes use machine auth even when a deployment's root path
        # overlaps a public or deprecated web prefix.
        if route_path.rstrip("/") == "/trading/api/binance-live-fills/ingest":
            if settings.BINANCE_LIVE_FILLS_INGEST_ENABLED != "true":
                return JSONResponse(status_code=404, content={"detail": "Not Found"})
            expected = settings.BINANCE_LIVE_FILLS_INGEST_TOKEN
            if not expected:
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Binance fills ingest token not configured"},
                )
            raw_headers = scope["headers"]
            header = b"x-binance-fills-ingest-token"
            supplied = Headers(raw=raw_headers).get(header.decode(), "")
            # Consume the credential at this boundary so downstream exception
            # frames and Sentry's request context cannot retain it in the scope.
            raw_headers[:] = [
                (key, value) for key, value in raw_headers if key.lower() != header
            ]
            if not hmac.compare_digest(supplied.encode(), expected.encode()):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Invalid Binance fills ingest token"},
                )
            return None

        if route_path.startswith(self.BINANCE_SPOT_PILOT_PATH_PREFIX):
            try:
                return self._refuse_binance_spot_pilot(request)
            except Exception:  # noqa: BLE001 - auth errors must not expose credentials
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Pilot authentication unavailable"},
                )
            finally:
                # Consume credentials even on a refusal or an exception.
                # Downstream ASGI/Sentry frames must not retain raw bytes.
                credentials = {
                    b"x-order-approval-token",
                    b"x-binance-spot-pilot-fillwire-token",
                }
                raw_headers = scope["headers"]
                raw_headers[:] = [
                    (key, value)
                    for key, value in raw_headers
                    if key.lower() not in credentials
                ]
        if route_path.startswith(self.ORDER_APPROVAL_BOARD_PATH_PREFIX):
            return self._refuse_order_approval_board(request)
        if route_path.startswith(self.ORDER_REQUESTS_PATH_PREFIX):
            return self._refuse_order_requests(request)
        if route_path.startswith(self.ORDER_DRAFTS_PATH_PREFIX):
            return self._refuse_order_drafts(request)
        if route_path.rstrip("/") == "/trading/api/collection-status":
            if (
                settings.COLLECTION_STATUS_ENABLED is not True
                or request.method != "GET"
            ):
                return JSONResponse(status_code=404, content={"detail": "Not Found"})
            expected = settings.COLLECTION_STATUS_TOKEN
            if not expected:
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Collection status token not configured"},
                )
            supplied = request.headers.get("X-Collection-Status-Token", "")
            if not hmac.compare_digest(
                supplied.encode("utf-8", "surrogateescape"),
                expected.encode("utf-8", "surrogateescape"),
            ):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Invalid collection status token"},
                )
            return None

        if (
            route_path.startswith(self.RESEARCH_MINUTES_INGEST_PATH_PREFIX)
            or route_path.rstrip("/") == "/trading/api/market-snapshot/kr"
            or route_path.rstrip("/") == "/trading/api/market-snapshot/upbit"
        ):
            if settings.RESEARCH_MINUTES_INGEST_ENABLED is not True:
                return JSONResponse(
                    status_code=404,
                    content={"detail": "Not Found"},
                )
            expected_token = settings.RESEARCH_MINUTES_INGEST_TOKEN
            if not expected_token:
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Research minutes ingest token not configured"},
                )
            header_name = settings.RESEARCH_MINUTES_INGEST_TOKEN_HEADER.strip()
            if not header_name:
                return JSONResponse(
                    status_code=403,
                    content={
                        "detail": "Research minutes ingest token header not configured"
                    },
                )
            supplied_token = request.headers.get(header_name, "")
            # Bytes, not str: Starlette decodes header values as latin-1, and
            # ``compare_digest`` on str raises TypeError for non-ASCII input —
            # a wrong token must be 401, never a 500.
            if not hmac.compare_digest(
                supplied_token.encode("utf-8", "surrogateescape"),
                expected_token.encode("utf-8", "surrogateescape"),
            ):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Invalid research minutes ingest token"},
                )
            return None

        scoring_path = route_path.rstrip("/")
        scoring_base = "/trading/api/candidate-scoring"
        scoring_runs = f"{scoring_base}/runs"
        is_scoring_run = scoring_path == scoring_runs or scoring_path.startswith(
            f"{scoring_runs}/"
        )
        is_kr_producer = scoring_path in (
            "/trading/api/kr-market-temperature",
            "/trading/api/crypto-market-temperature",
            "/trading/api/technical-rating",
            "/trading/api/kr-screener/runs",
            "/trading/api/kr-screener/grades",
        )
        # KR swing (hk 8231) and KR screener (hk 8614) share this read gate.
        benchmark_routes = "/trading/api/benchmarks"
        if scoring_path in (
            f"{benchmark_routes}/quantus_signals/runs",
            f"{benchmark_routes}/quantus_screener/runs",
            f"{benchmark_routes}/tradingview_screener/runs",
            f"{benchmark_routes}/toss_screener/runs",
        ):
            if not settings.benchmark_capture_enabled or request.method != "POST":
                return JSONResponse(status_code=404, content={"detail": "Not Found"})
            expected = settings.benchmark_capture_token
            supplied = request.headers.get("X-Benchmark-Capture-Token", "")
            if not expected or not supplied:
                return JSONResponse(status_code=403, content={"detail": "Scope denied"})
            if not hmac.compare_digest(supplied.encode(), expected.encode()):
                return JSONResponse(
                    status_code=401, content={"detail": "Authentication required"}
                )
            return None

        is_scoring_detail = (
            is_scoring_run
            or is_kr_producer
            or scoring_path
            in (
                f"{scoring_base}/plan-outcomes",
                "/trading/api/kr-swing/signals",
                "/trading/api/kr-screener/presets",
                "/trading/api/kr-screener/run-status",
                # hk 8600: the KR confirmed-signal read shares the same gate.
                "/trading/api/kr-signals",
                f"{benchmark_routes}/compare",
            )
        )
        if scoring_path == scoring_base or is_scoring_detail:
            allowed_method = request.method == "GET" or (
                is_kr_producer and request.method == "POST"
            )
            if not settings.candidate_scoring_enabled or not allowed_method:
                return JSONResponse(status_code=404, content={"detail": "Not Found"})
            expected = settings.candidate_scoring_read_token
            supplied = request.headers.get("X-Candidate-Scoring-Read-Token", "")
            if not expected or (is_scoring_detail and not supplied):
                return JSONResponse(status_code=403, content={"detail": "Scope denied"})
            if not hmac.compare_digest(supplied.encode(), expected.encode()):
                return JSONResponse(
                    status_code=401, content={"detail": "Authentication required"}
                )
            return None

        # Legacy paths must always pass through to deprecated router handlers.
        if self._is_legacy_deprecated_path(path):
            return None

        # news-ingestor bulk ingest API: dedicated machine-to-machine token auth.
        # This path deliberately bypasses session-cookie auth only after the
        # internal ingest token has been configured and validated.
        if path == self.NEWS_INGESTOR_BULK_INGEST_PATH:
            expected_token = settings.NEWS_INGESTOR_INGEST_TOKEN
            if not expected_token:
                return JSONResponse(
                    status_code=403,
                    content={"detail": "News ingestor ingest token not configured"},
                )
            header_name = settings.NEWS_INGESTOR_INGEST_TOKEN_HEADER.strip()
            if not header_name:
                return JSONResponse(
                    status_code=403,
                    content={
                        "detail": "News ingestor ingest token header not configured"
                    },
                )
            supplied_token = request.headers.get(header_name, "")
            if not hmac.compare_digest(supplied_token, expected_token):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Invalid news ingestor ingest token"},
                )
            return None

        # research-reports bulk ingest API: machine-to-machine token auth.
        if path == self.RESEARCH_REPORTS_BULK_INGEST_PATH:
            expected_token = settings.RESEARCH_REPORTS_INGEST_TOKEN
            if not expected_token:
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Research reports ingest token not configured"},
                )
            header_name = settings.RESEARCH_REPORTS_INGEST_TOKEN_HEADER.strip()
            if not header_name:
                return JSONResponse(
                    status_code=403,
                    content={
                        "detail": "Research reports ingest token header not configured"
                    },
                )
            supplied_token = request.headers.get(header_name, "")
            if not hmac.compare_digest(supplied_token, expected_token):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Invalid research reports ingest token"},
                )
            return None

        if path == PREFIX or path.startswith(PREFIX + "/"):
            if settings.RETRO_API_ENABLED is not True:
                return error("feature_off", "Feature unavailable.", 404)
            expected = settings.RETRO_API_READ_TOKEN
            if not expected:
                return error("scope_denied", "Scope denied.", 403)
            supplied = request.headers.get("X-Retro-Read-Token", "")
            if not supplied:
                return error("auth_missing", "Authentication required.", 401)
            if not hmac.compare_digest(supplied.encode(), expected.encode()):
                return error("auth_invalid", "Authentication invalid.", 401)
            if request.method != "GET" or path not in {
                f"{PREFIX}/{op}" for op in OPERATIONS
            }:
                return error("scope_denied", "Scope denied.", 403)
            return None

        # fillwire P0 — execution-ledger fills ingest + reconnect reconcile
        # trigger. Same prefix-token shape as the research-reports branch, and placed
        # ahead of the generic API/session logic on purpose: a valid session
        # cookie must never substitute for this dedicated machine token.
        if path.startswith(self.EXECUTION_LEDGER_INGEST_PATH_PREFIX):
            expected_token = settings.EXECUTION_LEDGER_INGEST_TOKEN
            if not expected_token:
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Execution ledger ingest token not configured"},
                )
            header_name = settings.EXECUTION_LEDGER_INGEST_TOKEN_HEADER.strip()
            if not header_name:
                return JSONResponse(
                    status_code=403,
                    content={
                        "detail": "Execution ledger ingest token header not configured"
                    },
                )
            supplied_token = request.headers.get(header_name, "")
            if not hmac.compare_digest(supplied_token, expected_token):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Invalid execution ledger ingest token"},
                )
            return None

        if (
            get_route_path(scope).rstrip("/")
            == "/trading/api/research/benzinga-pro/ingest"
        ):
            if settings.BENZINGA_PRO_INGEST_ENABLED is not True:
                return JSONResponse(status_code=404, content={"detail": "Not Found"})
            expected = settings.BENZINGA_PRO_INGEST_TOKEN
            header = settings.BENZINGA_PRO_INGEST_TOKEN_HEADER.strip()
            if not expected or not header:
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Benzinga Pro ingest token not configured"},
                )
            if not hmac.compare_digest(
                request.headers.get(header, "").encode("utf-8", "surrogateescape"),
                expected.encode("utf-8", "surrogateescape"),
            ):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Invalid Benzinga Pro ingest token"},
                )
            return None

        # hk 8221 — approve/pause. The read token never opens these paths and
        # every refusal happens before a database session exists.
        registry_path = get_route_path(scope).rstrip("/")
        activity_read = (
            request.method == "GET"
            and re.fullmatch(
                rf"{re.escape(self.STRATEGY_LIST_PATH)}/[^/]+/activity", registry_path
            )
            is not None
        )
        if (
            registry_path.startswith(f"{self.STRATEGY_LIST_PATH}/")
            and not activity_read
        ):
            return self._refuse_strategy_approval(request)

        if (
            registry_path in (self.STRATEGY_REGISTRY_READ_PATH, self.STRATEGY_LIST_PATH)
            or activity_read
        ):
            if not settings.STRATEGY_REGISTRY_READ_ENABLED:
                return JSONResponse(status_code=404, content={"detail": "Not Found"})
            expected = settings.STRATEGY_REGISTRY_READ_TOKEN
            if not expected.strip():
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Strategy registry token not configured"},
                )
            supplied = request.headers.get("X-Strategy-Registry-Token", "")
            if not hmac.compare_digest(
                supplied.encode("latin-1"),
                expected.encode("utf-8"),
            ):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Invalid strategy registry token"},
                )
            return None

        # hk 6343 — research minute-bar HTTP ingest + target read for the Go
        # quote collector. The gate is checked BEFORE the token so a disabled
        # surface answers 404 (the same shape an absent route would) and never
        # reveals whether a token is configured; both happen before any DB
        # access. An unset token (or header name) is fail-closed 403 and a wrong
        # token is 401; a session cookie is never a substitute.
        # hk 7464 — level-plan read API for fillwire. The gate is checked
        # before the token so a disabled surface answers 404 (the shape an
        # absent route has) and never reveals whether a token is configured.
        # Unset token/header is 403, a wrong token 401; a session cookie is
        # never a substitute.
        if path.startswith(self.LEVEL_PLANS_PATH_PREFIX):
            if settings.LEVEL_PLANS_ENABLED is not True:
                return JSONResponse(status_code=404, content={"detail": "Not Found"})
            expected_level_token = settings.LEVEL_PLANS_TOKEN
            if not expected_level_token:
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Level plans token not configured"},
                )
            level_header = settings.LEVEL_PLANS_TOKEN_HEADER.strip()
            if not level_header:
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Level plans token header not configured"},
                )
            supplied_level_token = request.headers.get(level_header, "")
            if not hmac.compare_digest(
                supplied_level_token.encode("utf-8", "surrogateescape"),
                expected_level_token.encode("utf-8", "surrogateescape"),
            ):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Invalid level plans token"},
                )
            return None

        # ROB-491 — external news-relevance judgment job surface (pending read
        # + judgment ingest). Same prefix-token shape as the Hermes branch;
        # both GET and POST require the token because the payloads expose
        # article batches.
        if path.startswith(self.NEWS_RELEVANCE_PATH_PREFIX):
            expected_token = settings.NEWS_RELEVANCE_INGEST_TOKEN
            if not expected_token:
                return JSONResponse(
                    status_code=403,
                    content={"detail": "News relevance ingest token not configured"},
                )
            header_name = settings.NEWS_RELEVANCE_INGEST_TOKEN_HEADER.strip()
            if not header_name:
                return JSONResponse(
                    status_code=403,
                    content={
                        "detail": "News relevance ingest token header not configured"
                    },
                )
            supplied_token = request.headers.get(header_name, "")
            if not hmac.compare_digest(supplied_token, expected_token):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Invalid news relevance ingest token"},
                )
            return None

        # ROB-816 PR 2 — Telegram webhook secret-token auth for the
        # order-proposals approval callback. Same prefix-token shape as the
        # Hermes / news-relevance branches above: Telegram's webhook
        # "secret token" mechanism supplies this header on every request,
        # so an unconfigured token or header name must fail closed (403)
        # rather than silently accept unauthenticated webhook traffic.
        if path.startswith(self.TELEGRAM_CALLBACK_PATH_PREFIX):
            expected_token = settings.ORDER_PROPOSALS_TELEGRAM_TOKEN
            if not expected_token:
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Telegram callback token not configured"},
                )
            header_name = settings.ORDER_PROPOSALS_TELEGRAM_TOKEN_HEADER.strip()
            if not header_name:
                return JSONResponse(
                    status_code=403,
                    content={"detail": "Telegram callback token header not configured"},
                )
            supplied_token = request.headers.get(header_name, "")
            if not hmac.compare_digest(supplied_token, expected_token):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Invalid Telegram callback token"},
                )
            return None

        # Allow public paths
        if self._is_public_path(path):
            return None

        # Allow explicitly public API paths without extra DB work
        if is_api_request and self._is_public_api_path(path):
            return None

        # Handle API endpoints with explicit public allowlist
        if is_api_request:
            user = await self._load_user(request)

            if not user:
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Authentication required for this endpoint."},
                )

            # Store user in scope state for downstream handlers
            scope.setdefault("state", {})
            scope["state"]["user"] = user
            return None

        # For HTML pages, check if user is authenticated
        if request.method == "GET":
            user = await self._load_user(request)

            # If not authenticated, redirect to login
            if not user:
                # Use relative path to avoid scheme mismatch behind reverse proxy
                next_url = (
                    f"{request.url.path}?{request.url.query}"
                    if request.url.query
                    else request.url.path
                )
                return RedirectResponse(
                    url=f"/web-auth/login?next={next_url}",
                    status_code=303,
                )

            # Store user in scope state for downstream handlers
            scope.setdefault("state", {})
            scope["state"]["user"] = user

        return None
