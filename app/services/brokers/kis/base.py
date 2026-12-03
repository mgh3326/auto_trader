"""Base KIS client with shared infrastructure for token management and rate limiting.

This module provides the foundation for all KIS sub-clients, handling:
- OAuth2 token management via Redis-backed cache
- Per-API rate limiting with sliding window
- HTTP request wrapper with 429 retry logic
"""

import asyncio
import inspect
import logging
import random
from typing import Any, ClassVar, cast
from urllib.parse import urlparse

import httpx

from app.core.async_rate_limiter import RateLimitExceededError, get_limiter
from app.core.config import settings
from app.core.exceptions import describe_exception
from app.services.brokers.credential_firewall import (
    assert_broker_credentials_allowed,
)
from app.services.brokers.kis.circuit_breaker import (
    get_kis_circuit_breaker,
    is_kis_connect_failure,
)
from app.services.brokers.kis.domestic_attempt import LiveSendDeadlineExceeded
from app.services.brokers.kis.pre_send import PreSendFreshnessError, PreSendHook
from app.services.brokers.kis.send_outcome import OrderSendOutcomeTracker
from app.services.brokers.kis.vts_distributed_gate import (
    DistributedGateUnavailable,
    VTSDistributedGate,
    get_vts_distributed_gate,
)
from app.services.brokers.token_issuance import (
    GatewaydTokenProvider,
    KISTokenIssuanceRateLimitedError,
    cache_only_refusal,
    ensure_gatewayd_token,
    is_cache_only_token_issuance,
    is_gatewayd_token_issuance,
)
from app.services.redis_token_manager import redis_token_manager

# Official KIS mock (VTS) REST host. Stable KIS constant — used only as an
# additional fail-closed discriminator ("this request is definitely mock"), never
# to gate a live request (live is openapi.koreainvestment.com:9443).
_KIS_MOCK_REST_HOSTS: frozenset[str] = frozenset(
    {"openapivts.koreainvestment.com:29443"}
)
_E1_EDGE_CLEANUP_TIMEOUT_SECONDS = 2.0
_E1_EDGE_CLEANUP_GRACE_SECONDS = 0.1


def _is_closed_loop_runtime_error(exc: RuntimeError) -> bool:
    return str(exc) == "Event loop is closed"


def _safe_parse_retry_after(value: str | None) -> float:
    """Safely parse Retry-After header, returning 0 on failure."""
    if not value:
        return 0.0
    try:
        return float(value)
    except (ValueError, TypeError):
        return 0.0


def _safe_status_code(response: object, *, default: int = 200) -> int:
    """Extract status code from response object safely."""
    value = getattr(response, "status_code", None)
    return value if isinstance(value, int) else default


def mask_account_identifier(value: str | None) -> str:
    """Return a non-reversible display value for a KIS account identifier.

    A fixed placeholder (not a suffix reveal) so no part of the configured
    account number or product code can leak into exceptions, logs, or MCP tool
    errors — regardless of whether the stored value is hyphenated or
    concatenated.
    """
    if not value:
        return ""
    return "[MASKED]"


def _raise_sanitized_http_status(response: httpx.Response, api_name: str) -> None:
    """``raise_for_status`` equivalent that never leaks the request URL or body.

    httpx's default ``HTTPStatusError`` message embeds the full request URL —
    which carries ``CANO``/``ACNT_PRDT_CD`` query params on KIS GET calls — plus
    a response-body snippet, and that text propagates into logs and MCP tool
    errors. Re-raise the same exception type (with ``request``/``response``
    attached for status-code retry handling) but restrict the message to the
    status code and API name. ``from None`` is required: the original message
    must not survive via ``__cause__``/``__context__`` into traceback
    rendering, ``logging.exception``, or Sentry's exception-chain walk.
    """
    try:
        response.raise_for_status()
    except httpx.HTTPStatusError as exc:
        raise httpx.HTTPStatusError(
            f"KIS API HTTP {_safe_status_code(exc.response)} error: {api_name}",
            request=exc.request,
            response=exc.response,
        ) from None


def _log_kis_api_failure(
    api_name: str,
    endpoint: str,
    tr_id: str,
    request_keys: list[str],
    msg_cd: str,
    msg1: str,
) -> None:
    """Log KIS API failure with structured context."""
    logging.error(
        "KIS API 실패: api_name=%s, endpoint=%s, tr_id=%s, request_keys=%s, msg_cd=%s, msg1=%s",
        api_name,
        endpoint,
        tr_id,
        sorted(request_keys),
        msg_cd,
        msg1,
    )
    if msg_cd == "OPSQ2001" or "CMA_EVLU_AMT_ICLD_YN" in str(msg1):
        logging.warning(
            "OPSQ2001/CMA_EVLU_AMT_ICLD_YN 감지: api_name=%s, endpoint=%s, tr_id=%s",
            api_name,
            endpoint,
            tr_id,
        )


class BaseKISClient:
    """Shared infrastructure for all KIS sub-clients.

    Provides:
    - Token management (fetch, cache, refresh)
    - Per-API rate limiting
    - HTTP request wrapper with retry logic

    Sub-clients should inherit from this class and use the protected
    methods for API calls.
    """

    _shared_http_client: ClassVar[httpx.AsyncClient | None] = None
    _shared_http_client_owner: ClassVar[object | None] = None
    _shared_http_client_entered: ClassVar[bool] = False
    _shared_client_lock: ClassVar[asyncio.Lock | None] = None
    _shared_http_client_builder_token: ClassVar[tuple[int, int] | None] = None

    def __init__(self) -> None:
        """Initialize base client with headers and token manager."""
        # #1257: refused inside a broker_credentials_blocked context.
        assert_broker_credentials_allowed("KIS client")
        self._hdr_base = {
            "appkey": self._settings.kis_app_key,
            "appsecret": self._settings.kis_app_secret,
            "tr_id": "FHPST01710000",
            "custtype": "P",
        }
        self._token_manager = redis_token_manager
        self._unmapped_rate_limit_keys_logged: set[str] = set()
        if type(self)._shared_client_lock is None:
            type(self)._shared_client_lock = asyncio.Lock()
        # ROB-892: injected distributed admit gate for KIS mock (VTS) calls.
        # ``None`` means "use the process-wide singleton"; tests override this
        # to point at a disposable Redis. Live dispatch never reaches acquire().
        self._vts_gate: VTSDistributedGate | None = None

    @property
    def _http_client(self) -> httpx.AsyncClient | None:
        return type(self)._shared_http_client

    @_http_client.setter
    def _http_client(self, client: httpx.AsyncClient | None) -> None:
        type(self)._shared_http_client = client

    @property
    def _http_client_owner(self) -> object | None:
        return type(self)._shared_http_client_owner

    @_http_client_owner.setter
    def _http_client_owner(self, owner: object | None) -> None:
        type(self)._shared_http_client_owner = owner

    @property
    def _http_client_entered(self) -> bool:
        return type(self)._shared_http_client_entered

    @_http_client_entered.setter
    def _http_client_entered(self, entered: bool) -> None:
        type(self)._shared_http_client_entered = entered

    @property
    def _client_lock(self) -> asyncio.Lock:
        lock = type(self)._shared_client_lock
        if lock is None:
            lock = asyncio.Lock()
            type(self)._shared_client_lock = lock
        return lock

    @property
    def _settings(self):
        """Access to application settings."""
        return settings

    def _kis_url(self, path: str) -> str:
        base_url = getattr(self._settings, "kis_base_url", "").rstrip("/")
        if not base_url:
            base_url = "https://openapi.koreainvestment.com:9443"
        return f"{base_url}{path}"

    def _vts_gate_scope(self, url: str, headers: dict[str, str]) -> str | None:
        """Return the ROB-892 distributed-gate scope key, or None to bypass.

        Three-way contract (ROB-892 + independent review):

        * Mock dispatch (``self._is_mock_client`` True, OR the request netloc
          matches the configured mock base / the official KIS mock host) → MUST
          gate. If the scope cannot be built safely (malformed/empty URL or
          empty ``appkey``), raise ``DistributedGateUnavailable`` (HTTP=0,
          fail-closed). A mock request must NEVER silently bypass the gate.
        * Live or custom test host, or non-string (MagicMock) settings/URL →
          return None so Redis is contacted zero times.

        Robust against malformed URLs: a ``urlsplit`` ``ValueError`` (e.g. an
        invalid IPv6 ``kis_mock_base_url``) is absorbed — it never leaks as a
        generic exception that the outer breaker would mistake for KIS
        reachability. A malformed mock config fails CLOSED for mock dispatch but
        must NOT break a valid live request.
        """
        from urllib.parse import urlsplit

        from app.services.brokers.kis.vts_distributed_gate import (
            build_vts_gate_scope_key,
        )

        is_mock_client = getattr(self, "_is_mock_client", False) is True

        mock_base = getattr(self._settings, "kis_mock_base_url", "")
        mock_netloc = ""
        if isinstance(mock_base, str):
            try:
                mock_netloc = urlsplit(mock_base.rstrip("/")).netloc.lower()
            except ValueError:
                mock_netloc = ""  # malformed mock base -> treated as unscopable

        request_netloc = ""
        if isinstance(url, str):
            try:
                request_netloc = urlsplit(url).netloc.lower()
            except ValueError:
                request_netloc = ""  # malformed request URL -> handled below

        targets_mock_host = bool(request_netloc) and (
            (bool(mock_netloc) and request_netloc == mock_netloc)
            or request_netloc in _KIS_MOCK_REST_HOSTS
        )

        if not (is_mock_client or targets_mock_host):
            # Live host, custom test host, MagicMock unit-test settings/url, or
            # a malformed mock config for a non-mock request -> gate is a no-op,
            # Redis untouched. A malformed mock_base_url must NOT break live.
            return None

        # Mock dispatch: fail closed if the scope cannot be built safely rather
        # than letting the request through unthrottled (fail-open) or leaking a
        # ValueError that the breaker would mistake for KIS reachability.
        if not request_netloc:
            raise DistributedGateUnavailable(
                "KIS mock dispatch URL has no host (or is malformed); cannot "
                "scope the distributed gate (HTTP=0 fail-closed)"
            )
        app_key = str(headers.get("appkey") or "") if isinstance(headers, dict) else ""
        if not app_key:
            raise DistributedGateUnavailable(
                "KIS mock dispatch has no appkey credential fingerprint; "
                "cannot scope the distributed gate (HTTP=0 fail-closed)"
            )
        return build_vts_gate_scope_key(host=request_netloc, app_key=app_key)

    async def _await_vts_gate(
        self,
        scope_key: str,
        *,
        freshness_hook: PreSendHook | None,
        call_class: str,
    ) -> None:
        """Admit one mock request through the distributed gate (ROB-892).

        Uses the injected ``_vts_gate`` when set (tests), otherwise the
        process-wide singleton. Raises ``DistributedGateUnavailable`` on any
        Redis failure/deadline — a stable pre-dispatch failure (HTTP=0).
        """
        gate = self._vts_gate
        if gate is None:
            gate = await get_vts_distributed_gate()
        await gate.acquire(
            scope_key, freshness_hook=freshness_hook, call_class=call_class
        )

    async def _get_limiter(self, api_key: str, *, rate: int, period: float) -> Any:
        return await get_limiter("kis", api_key, rate=rate, period=period)

    def _build_http_client(self, timeout: float) -> object:
        return httpx.AsyncClient(timeout=timeout)

    def _current_http_client_builder_token(self) -> tuple[int, int]:
        return (id(type(self)._build_http_client), id(httpx.AsyncClient))

    async def _open_http_client(self, timeout: float) -> httpx.AsyncClient:
        client_owner = self._build_http_client(timeout)
        self._http_client_owner = client_owner
        type(
            self
        )._shared_http_client_builder_token = self._current_http_client_builder_token()

        owner = cast(Any, client_owner)
        if callable(getattr(owner, "__aenter__", None)):
            entered = owner.__aenter__()
            if inspect.isawaitable(entered):
                client = cast(httpx.AsyncClient, await entered)
            else:
                client = cast(httpx.AsyncClient, entered)
            self._http_client = client
            self._http_client_entered = True
            return client

        client = cast(httpx.AsyncClient, client_owner)
        self._http_client = client
        self._http_client_entered = False
        return client

    async def _close_client_resources(
        self,
        *,
        client: httpx.AsyncClient | None,
        client_owner: object | None,
        client_entered: bool,
    ) -> None:
        try:
            if client_owner is not None and client_entered:
                aexit = getattr(client_owner, "__aexit__", None)
                if callable(aexit):
                    result = aexit(None, None, None)
                    if inspect.isawaitable(result):
                        await result
                    logging.debug("KIS HTTP client closed")
                    return

            if client is not None:
                aclose = getattr(client, "aclose", None)
                if callable(aclose):
                    result = aclose()
                    if inspect.isawaitable(result):
                        await result
                logging.debug("KIS HTTP client closed")
        except RuntimeError as exc:
            if not _is_closed_loop_runtime_error(exc):
                raise
            logging.debug(
                "Skipping KIS HTTP client close because its event loop is already closed"
            )

    async def _ensure_client(self, timeout: float | None = None) -> httpx.AsyncClient:
        """Get or create the persistent HTTP client (lazy initialization)."""
        current_builder_token = self._current_http_client_builder_token()
        client_to_close: httpx.AsyncClient | None = None
        owner_to_close: object | None = None
        entered_to_close = False

        async with self._client_lock:
            if (
                self._http_client is not None
                and type(self)._shared_http_client_builder_token is not None
                and type(self)._shared_http_client_builder_token
                != current_builder_token
            ):
                client_to_close = self._http_client
                owner_to_close = self._http_client_owner
                entered_to_close = self._http_client_entered
                self._http_client = None
                self._http_client_owner = None
                self._http_client_entered = False
                type(self)._shared_http_client_builder_token = None

        if client_to_close is not None or owner_to_close is not None:
            await self._close_client_resources(
                client=client_to_close,
                client_owner=owner_to_close,
                client_entered=entered_to_close,
            )

        if self._http_client is None:
            async with self._client_lock:
                if self._http_client is None:
                    _ = await self._open_http_client(timeout or 10.0)
        assert self._http_client is not None
        return self._http_client

    async def close(self) -> None:
        """Close the HTTP client and release resources."""
        async with self._client_lock:
            client = self._http_client
            client_owner = self._http_client_owner
            client_entered = self._http_client_entered

            self._http_client = None
            self._http_client_owner = None
            self._http_client_entered = False
            type(self)._shared_http_client_builder_token = None

        await self._close_client_resources(
            client=client,
            client_owner=client_owner,
            client_entered=client_entered,
        )

    def _token_request_timeout(self) -> float:
        """Return the OAuth token request timeout for this KIS environment."""
        return 5.0

    async def _fetch_token(self) -> tuple[str, int, str | None]:
        """Fetch new OAuth2 token from KIS API.

        ROB-700: the token POST is guarded by the SAME per-process circuit
        breaker as the data dispatch (ROB-699). During a KIS maintenance window
        the token fetch connect-times-out FIRST (before any data call), so
        guarding it here is what lets the breaker open at all. After N
        consecutive token connect-failures ``before_request`` fail-fasts with
        ``KISCircuitOpen`` (zero HTTP, zero wait) and every KIS reader hits its
        Toss fallback / warning immediately. A 401 / invalid-key / non-JSON
        body means KIS RESPONDED (reachable) and must NOT trip the breaker.

        The breaker check is per-attempt, inside this call, before the network
        POST — the token single-flight (``refresh_token_with_lock``) and the
        cached-token fast path in ``_ensure_token`` are unchanged.

        Returns:
            Tuple of (access_token, expires_in_seconds)

        Raises:
            KISCircuitOpen: When the breaker is open (fail-fast, no HTTP).
            httpx.HTTPStatusError / httpx.RequestError: On HTTP/transport errors.
            KeyError: If response doesn't contain access_token.
        """
        breaker = get_kis_circuit_breaker()
        # ROB-699 invariant preserved: the breaker check stays OUTSIDE the
        # classify try/except so a KISCircuitOpen propagates unclassified. The
        # lease token + cancellation-phase contract (ROB-892) is applied here
        # too so a cancelled token POST is not misclassified as KIS-reachable.
        # OAuth token issuance is intentionally NOT routed through the VTS Redis
        # gate (separate /oauth2/token endpoint/quota).
        lease = breaker.before_request()
        http_started = False
        response_seen = False
        try:
            token_timeout = self._token_request_timeout()
            cli = await self._ensure_client(timeout=token_timeout)
            http_started = True
            r = await cli.post(
                self._kis_url("/oauth2/token"),
                data={
                    "grant_type": "client_credentials",
                    "appkey": self._settings.kis_app_key,
                    "appsecret": self._settings.kis_app_secret,
                },
                timeout=token_timeout,
            )
            response_seen = True
            response = r.json()
            if isinstance(response, dict) and response.get("msg_cd") == "EGW00133":
                raise KISTokenIssuanceRateLimitedError()
            access_token = response["access_token"]
            expires_in = response.get("expires_in", 3600)
            expires_at = response.get("access_token_token_expired")
        except asyncio.CancelledError:
            if response_seen:
                breaker.record_reachable_error(lease)
            elif http_started:
                breaker.record_indeterminate(lease)
            else:
                breaker.release_probe(lease)
            raise
        except BaseException as exc:  # noqa: BLE001 — classify then re-raise unchanged
            if is_kis_connect_failure(exc):
                breaker.record_failure(lease)  # connect/read outage -> trips after N
            else:
                breaker.record_reachable_error(
                    lease
                )  # KIS responded (401/KeyError/JSON)
            raise
        breaker.record_success(lease)
        logging.info("KIS 새 토큰 발급 완료")
        return (
            access_token,
            expires_in,
            expires_at if isinstance(expires_at, str) else None,
        )

    def _token_provider_label(self) -> str:
        """Provider label for cache_only refusals. Subclasses that own a mock
        token namespace without ``_is_mock_client`` override this."""
        if getattr(self, "_is_futures_mock_client", False):
            return "kis-futures-mock"
        return "kis-mock" if getattr(self, "_is_mock_client", False) else "kis-live"

    def _gatewayd_token_provider(self) -> GatewaydTokenProvider | None:
        """gatewayd provider label, or ``None`` when this client self-issues.

        The futures-mock token namespace has no gatewayd provider (hk 6022):
        asking gatewayd to ensure one could only write a different namespace,
        so the futures mock client falls through to the self-issue path below.
        """
        if getattr(self, "_is_futures_mock_client", False):
            return None
        return "kis-mock" if getattr(self, "_is_mock_client", False) else "kis-live"

    async def _ensure_token(self) -> None:
        """Ensure valid access token is available.

        Uses Redis-backed token manager for caching and distributed lock
        to prevent thundering herd on token refresh.
        """
        # #1257: covers the import-time module client too (no token read).
        assert_broker_credentials_allowed("KIS token")
        token = await self._token_manager.get_token()
        if token:
            self._settings.kis_access_token = token
            logging.debug("KIS access token ready for request")
            return

        if is_cache_only_token_issuance(self._settings):
            # cache_only: a miss or expiry refuses before any lock, OAuth, or write.
            raise cache_only_refusal(self._token_provider_label())

        if is_gatewayd_token_issuance(self._settings):
            provider = self._gatewayd_token_provider()
            if provider is not None:

                async def ensure_from_gatewayd() -> None:
                    await ensure_gatewayd_token(provider, settings_obj=self._settings)

                self._settings.kis_access_token = (
                    await self._token_manager.ensure_token_from_gateway(
                        ensure_from_gatewayd
                    )
                )
                logging.info(
                    "KIS access token ensured by gatewayd and applied from Redis"
                )
                return

        async def token_fetcher() -> tuple[str, int, str | None]:
            return await self._fetch_token()

        self._settings.kis_access_token = (
            await self._token_manager.refresh_token_with_lock(token_fetcher)
        )
        logging.info("KIS access token refreshed and applied")

    def _calculate_retry_delay(self, *, attempt: int, retry_after: float) -> float:
        """Calculate wait time for retry: use Retry-After if positive, else exponential backoff."""
        if retry_after > 0:
            return retry_after
        base_delay = self._settings.api_rate_limit_retry_429_base_delay
        return base_delay * (2**attempt) + random.uniform(0, 0.1)

    async def _execute_http_request(
        self,
        client: httpx.AsyncClient,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        params: dict[str, Any] | None,
        json_body: dict[str, Any] | None,
        timeout: float,
    ) -> httpx.Response:
        """Dispatch a single HTTP request (GET or POST)."""
        if method.upper() == "GET":
            return await client.get(
                url, headers=headers, params=params, timeout=timeout
            )
        return await client.post(url, headers=headers, json=json_body, timeout=timeout)

    def _parse_kis_response(
        self,
        response: httpx.Response,
        api_name: str,
    ) -> tuple[dict[str, Any], bool]:
        """Parse and validate KIS API response.

        Returns:
            Tuple of (parsed_data, is_rate_limited).
        """
        status_code = _safe_status_code(response)

        try:
            data = response.json()
        except ValueError as exc:
            if status_code >= 400:
                _raise_sanitized_http_status(response, api_name)
            raise RuntimeError(f"KIS API non-JSON response: {api_name}") from exc

        if not isinstance(data, dict):
            if status_code >= 400:
                _raise_sanitized_http_status(response, api_name)
            raise RuntimeError(f"KIS API non-JSON response: {api_name}")

        if status_code >= 400 and status_code != 500:
            _raise_sanitized_http_status(response, api_name)

        rt_cd = data.get("rt_cd")
        msg_cd = str(data.get("msg_cd", ""))
        msg1 = str(data.get("msg1", ""))

        is_rate_limited = False
        if rt_cd != "0":
            rate_limit_heuristics = ["RATE", "LIMIT", "요청제한", "초과"]
            is_rate_limited = any(
                h in msg_cd.upper() or h in msg1.upper() for h in rate_limit_heuristics
            )

        return data, is_rate_limited

    async def _request_with_rate_limit(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout: float = 5.0,
        api_name: str = "unknown",
        tr_id: str | None = None,
        retry_request_errors: bool = True,
        max_retries_override: int | None = None,
        do_not_retry_rate_limit_msg_codes: frozenset[str] = frozenset(),
        pre_send_hook: PreSendHook | None = None,
        send_outcome: OrderSendOutcomeTracker | None = None,
    ) -> dict[str, Any]:
        """Make HTTP request with rate limiting and 429 retry logic.

        Args:
            method: HTTP method ("GET" or "POST")
            url: Full URL to request
            headers: Request headers (including authorization)
            params: Query parameters for GET requests
            json_body: JSON body for POST requests
            timeout: Request timeout in seconds
            api_name: Human-readable API name for logging
            tr_id: KIS TR_ID for per-API rate limiting
            retry_request_errors: whether to retry on httpx.RequestError (timeouts, etc)
            max_retries_override: cap the retry count for this call. ROB-645 order
                submission passes ``0`` so a timed-out or rate-limited (EGW00215)
                order POST is sent exactly once and never re-POSTed.
            do_not_retry_rate_limit_msg_codes: provider business-error codes that
                the caller retries at a narrower layer instead.

        Returns:
            Parsed JSON response

        Raises:
            RuntimeError: On KIS API errors after retries exhausted
            RateLimitExceededError: When rate limit retries exhausted
            httpx.HTTPStatusError: On HTTP errors after retries exhausted
        """
        data, _headers = await self._request_with_rate_limit_with_headers(
            method,
            url,
            headers=headers,
            params=params,
            json_body=json_body,
            timeout=timeout,
            api_name=api_name,
            tr_id=tr_id,
            retry_request_errors=retry_request_errors,
            max_retries_override=max_retries_override,
            do_not_retry_rate_limit_msg_codes=do_not_retry_rate_limit_msg_codes,
            pre_send_hook=pre_send_hook,
            send_outcome=send_outcome,
        )
        return data

    async def _request_with_rate_limit_with_headers(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout: float = 5.0,
        api_name: str = "unknown",
        tr_id: str | None = None,
        retry_request_errors: bool = True,
        max_retries_override: int | None = None,
        do_not_retry_rate_limit_msg_codes: frozenset[str] = frozenset(),
        pre_send_hook: PreSendHook | None = None,
        send_outcome: OrderSendOutcomeTracker | None = None,
    ) -> tuple[dict[str, Any], dict[str, str]]:
        """ROB-699 — breaker-guarded wrapper over the KIS dispatch.

        When the per-process circuit is OPEN this raises ``KISCircuitOpen`` before
        any rate-limit wait or HTTP call, so /invest KIS→Toss fallbacks fire in
        ~0ms. Closed = pure passthrough. See ``circuit_breaker.py``.
        """
        # #1257: refused before any breaker lease, rate-limit wait or send.
        assert_broker_credentials_allowed("KIS request")
        breaker = get_kis_circuit_breaker()
        # before_request returns an opaque lease token identifying THIS request.
        # On a pre-dispatch abort we release ONLY this request's lease, so an
        # old request can never release another request's HALF_OPEN probe (P1).
        lease = breaker.before_request()
        # Cancellation-phase contract: the breaker outcome for a CancelledError
        # depends on how far THIS dispatch progressed. ``send_outcome`` is None
        # for reads/token, so an internal phase holder is threaded through the
        # retry loop (monotonic high-water marks) and read on cancellation:
        #   * no HTTP started -> HTTP=0, release lease, keep HALF_OPEN;
        #   * HTTP started, no response -> outcome unknown -> re-OPEN + cooldown;
        #   * response seen -> KIS reachable -> CLOSED.
        phase = {"http_started": False, "response_seen": False}
        try:
            result = await self._dispatch_rate_limited_with_headers(
                method,
                url,
                headers=headers,
                params=params,
                json_body=json_body,
                timeout=timeout,
                api_name=api_name,
                tr_id=tr_id,
                retry_request_errors=retry_request_errors,
                max_retries_override=max_retries_override,
                do_not_retry_rate_limit_msg_codes=do_not_retry_rate_limit_msg_codes,
                pre_send_hook=pre_send_hook,
                send_outcome=send_outcome,
                _phase=phase,
            )
        except (
            PreSendFreshnessError,
            DistributedGateUnavailable,
            LiveSendDeadlineExceeded,
        ):
            # Phase-aware: if a response was already seen on an earlier retry,
            # KIS reachability is proven -> reachable (CLOSED). If an earlier
            # retry started HTTP without a response, its outcome remains unknown
            # -> re-OPEN the owning HALF_OPEN probe. Only a request that never
            # started HTTP is a true pre-dispatch abort (HTTP=0) whose lease can
            # be released for an immediate next probe.
            if phase["response_seen"]:
                breaker.record_reachable_error(lease)
            elif phase["http_started"]:
                breaker.record_indeterminate(lease)
            else:
                breaker.release_probe(lease)
            raise
        except asyncio.CancelledError:
            if phase["response_seen"]:
                breaker.record_reachable_error(lease)
            elif phase["http_started"]:
                # HTTP started, no response -> outcome unknown. Owner-only
                # re-OPEN; CLOSED/stale/non-owner cancellation is a no-op (a
                # normal disconnect must never inflate the failure count).
                breaker.record_indeterminate(lease)
            else:
                breaker.release_probe(lease)
            raise
        except BaseException as exc:  # noqa: BLE001 — classify then re-raise unchanged
            if is_kis_connect_failure(exc):
                breaker.record_failure(lease)
            else:
                breaker.record_reachable_error(lease)
            raise
        breaker.record_success(lease)
        return result

    async def _dispatch_rate_limited_with_headers(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout: float = 5.0,
        api_name: str = "unknown",
        tr_id: str | None = None,
        retry_request_errors: bool = True,
        max_retries_override: int | None = None,
        do_not_retry_rate_limit_msg_codes: frozenset[str] = frozenset(),
        pre_send_hook: PreSendHook | None = None,
        send_outcome: OrderSendOutcomeTracker | None = None,
        _phase: dict[str, bool] | None = None,
    ) -> tuple[dict[str, Any], dict[str, str]]:
        """Like :meth:`_request_with_rate_limit` but also returns response headers.

        Returns:
            ``(parsed_data, response_headers)`` — headers are a plain ``dict[str, str]``
            (httpx Headers flattened, case-preserved per item).

        Notes:
            Some KIS endpoints (notably ``/uapi/domestic-stock/v1/trading/inquire-balance``)
            signal continuation through the ``tr_cont`` response header rather than the
            response body. Callers that need that signal use this method; everyone else
            should keep using :meth:`_request_with_rate_limit`.
        """
        # ROB-892: classify the VTS scope ONCE, safely, BEFORE any urlparse so a
        # malformed URL (or a MagicMock unit-test url) cannot leak as a generic
        # ValueError that the outer breaker would mistake for KIS reachability.
        # Reused across the retry loop.
        vts_scope = self._vts_gate_scope(url, headers)
        try:
            api_path = urlparse(url).path or "/unknown"
        except (ValueError, TypeError):
            api_path = "/unknown"
        api_key = f"{tr_id or 'unknown'}|{api_path}"

        rate, period = self._get_rate_limit_for_api(api_key)
        limiter = await self._get_limiter(api_key, rate=rate, period=period)
        max_retries = (
            max_retries_override
            if max_retries_override is not None
            else self._settings.api_rate_limit_retry_429_max
        )

        last_error: Exception | None = None

        for attempt in range(max_retries + 1):
            await limiter.acquire(
                blocking_callback=lambda w: logging.warning(
                    "[%s] Rate limit wait: %.3fs (api=%s)",
                    "kis",
                    w,
                    api_name,
                )
            )

            try:
                client = await self._ensure_client(timeout=timeout)
                attempt_evidence = None
                if method.upper() == "POST" and api_name in {
                    "order_korea_stock",
                    "cancel_korea_order",
                }:
                    from .domestic_attempt import current_attempt

                    attempt_evidence = current_attempt()
                timeout_seconds = (
                    attempt_evidence.authority_timeout_seconds
                    if attempt_evidence is not None
                    else None
                )
                deadline = (
                    asyncio.get_running_loop().time() + timeout_seconds
                    if timeout_seconds is not None
                    else None
                )
                if (
                    attempt_evidence is not None
                    and attempt_evidence.plan_deadline is not None
                ):
                    deadline = (
                        min(deadline, attempt_evidence.plan_deadline)
                        if deadline is not None
                        else attempt_evidence.plan_deadline
                    )
                timeout_context = asyncio.timeout_at(deadline)
                try:
                    try:
                        async with timeout_context:
                            # The E1 deadline starts before the hook takes any
                            # authority locks and covers the whole HTTP body.
                            if vts_scope is not None:
                                await self._await_vts_gate(
                                    vts_scope,
                                    freshness_hook=pre_send_hook,
                                    call_class=api_name,
                                )
                            elif pre_send_hook is not None:
                                await pre_send_hook()
                            if deadline is not None and (
                                asyncio.get_running_loop().time() >= deadline
                            ):
                                raise LiveSendDeadlineExceeded(
                                    "KIS live send authority expired"
                                )
                            if attempt_evidence is not None:
                                attempt_evidence.dispatched()
                            if send_outcome is not None:
                                send_outcome.mark_dispatched()
                            if _phase is not None:
                                _phase["http_started"] = True
                            response = await self._execute_http_request(
                                client,
                                method,
                                url,
                                headers=headers,
                                params=params,
                                json_body=json_body,
                                timeout=timeout,
                            )
                            if attempt_evidence is not None:
                                attempt_evidence.retain_response(response)
                            if _phase is not None:
                                _phase["response_seen"] = True
                    except TimeoutError as exc:
                        if timeout_context.expired():
                            raise LiveSendDeadlineExceeded(
                                "KIS live send authority expired"
                            ) from exc
                        raise
                finally:
                    if attempt_evidence is not None:
                        if attempt_evidence.ack_commit_required:
                            from app.services.brokers.kis.live_tasks import (
                                settle_within,
                            )

                            try:
                                await settle_within(
                                    attempt_evidence.http_finished(),
                                    seconds=_E1_EDGE_CLEANUP_TIMEOUT_SECONDS,
                                    grace=_E1_EDGE_CLEANUP_GRACE_SECONDS,
                                )
                            except Exception as exc:  # noqa: BLE001 - retain the ACK
                                logging.error(
                                    "kis live edge cleanup unproven: error_class=%s",
                                    type(exc).__name__,
                                )
                        else:
                            await attempt_evidence.http_finished()
                if attempt_evidence is not None:
                    attempt_evidence.capture_acknowledgment()
                    if (
                        attempt_evidence.ack_commit_required
                        and attempt_evidence.acknowledgment is not None
                    ):
                        await attempt_evidence.ack_committed.wait()
                status_code = _safe_status_code(response)
                if send_outcome is not None:
                    send_outcome.mark_http_response(status_code)
                    # Preserve headers/status before the response parser can
                    # raise for a proxy HTML error or a non-500 HTTP status.
                    # Parsed-body correlation IDs are added below only after
                    # parsing succeeds.
                    try:
                        send_outcome.record_response_protocol(
                            response=response,
                            endpoint_url=url,
                            response_body=None,
                        )
                    except Exception:
                        # Observation must not replace the parser/retry path.
                        pass

                if status_code == 429:
                    if attempt >= max_retries:
                        break
                    retry_after = _safe_parse_retry_after(
                        response.headers.get("Retry-After")
                    )
                    wait_time = self._calculate_retry_delay(
                        attempt=attempt, retry_after=retry_after
                    )
                    logging.warning(
                        "[%s] 429 received for %s, attempt %d/%d, waiting %.3fs",
                        "kis",
                        api_name,
                        attempt + 1,
                        max_retries + 1,
                        wait_time,
                    )
                    await asyncio.sleep(wait_time)
                    continue

                data, is_rate_limited = self._parse_kis_response(response, api_name)
                if send_outcome is not None:
                    try:
                        send_outcome.record_response_protocol(
                            response=response,
                            endpoint_url=url,
                            response_body=data,
                        )
                    except Exception:
                        # Observation must not replace a successful response.
                        pass

                msg_cd = str(data.get("msg_cd", ""))
                if (
                    is_rate_limited
                    and msg_cd not in do_not_retry_rate_limit_msg_codes
                    and attempt < max_retries
                ):
                    wait_time = self._calculate_retry_delay(
                        attempt=attempt, retry_after=0
                    )
                    msg1 = str(data.get("msg1", ""))
                    logging.warning(
                        "[%s] Rate limit heuristic triggered for %s: %s %s, attempt %d/%d, waiting %.3fs",
                        "kis",
                        api_name,
                        msg_cd,
                        msg1,
                        attempt + 1,
                        max_retries + 1,
                        wait_time,
                    )
                    await asyncio.sleep(wait_time)
                    continue

                return data, dict(response.headers)

            except httpx.HTTPStatusError as e:
                last_error = e
                if e.response.status_code == 429 and attempt < max_retries:
                    wait_time = self._calculate_retry_delay(
                        attempt=attempt, retry_after=0
                    )
                    logging.warning(
                        "[%s] HTTP 429 for %s, attempt %d/%d, waiting %.3fs",
                        "kis",
                        api_name,
                        attempt + 1,
                        max_retries + 1,
                        wait_time,
                    )
                    await asyncio.sleep(wait_time)
                    continue
                raise
            except httpx.RequestError as e:
                last_error = e
                if retry_request_errors and attempt < max_retries:
                    wait_time = self._calculate_retry_delay(
                        attempt=attempt, retry_after=0
                    )
                    logging.warning(
                        "[%s] Request error for %s: %s, attempt %d/%d, retrying in %.3fs",
                        "kis",
                        api_name,
                        describe_exception(e),
                        attempt + 1,
                        max_retries + 1,
                        wait_time,
                    )
                    await asyncio.sleep(wait_time)
                    continue
                raise

        raise RateLimitExceededError(
            f"KIS rate limit retries exhausted for {api_name}: "
            f"{describe_exception(last_error) if last_error is not None else 'rate limited'}"
        )

    def _get_rate_limit_for_api(self, api_key: str) -> tuple[int, float]:
        """Get rate limit for a specific API key, falling back to defaults.

        Args:
            api_key: API identifier in format "TR_ID|/path"

        Returns:
            Tuple of (rate, period) where rate is requests per period
        """

        def _safe_rate(value: Any, default: int) -> int:
            try:
                parsed = int(cast(Any, value))
            except (TypeError, ValueError):
                return default
            return parsed if parsed > 0 else default

        def _safe_period(value: Any, default: float) -> float:
            try:
                parsed = float(cast(Any, value))
            except (TypeError, ValueError):
                return default
            return parsed if parsed > 0 else default

        default_rate = _safe_rate(
            getattr(self._settings, "kis_rate_limit_rate", 19), 19
        )
        default_period = _safe_period(
            getattr(self._settings, "kis_rate_limit_period", 1.0), 1.0
        )

        api_limits = getattr(self._settings, "kis_api_rate_limits", {})
        if isinstance(api_limits, dict) and api_key in api_limits:
            limit_config = api_limits[api_key]
            if isinstance(limit_config, dict):
                rate = _safe_rate(limit_config.get("rate"), default_rate)
                period = _safe_period(limit_config.get("period"), default_period)
                return rate, period

        if api_key not in self._unmapped_rate_limit_keys_logged:
            logging.warning(
                "[kis] Unmapped API rate limit for %s, using defaults (%s/%ss)",
                api_key,
                default_rate,
                default_period,
            )
            self._unmapped_rate_limit_keys_logged.add(api_key)
        return default_rate, default_period
