import json
import os
import re
from dataclasses import dataclass
from typing import Annotated, Any, Literal

from pydantic import Field, SecretStr, ValidationInfo, field_validator
from pydantic.fields import FieldInfo
from pydantic_settings import (
    BaseSettings,
    NoDecode,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

ApiRateLimitEntry = dict[str, int | float]
ApiRateLimitMap = dict[str, ApiRateLimitEntry]

# ROB-1310 BLOCKER-2: Sentry measured the whole-portfolio cold compose regime
# at get_holdings 14.36s / get_operating_briefing p95 16.28s. A waiter's wait
# budget (wait_seconds + a lease-renewal cushion, see
# TossPortfolioSnapshotCache._owner_wait_budget_seconds) must stay above this
# regime or every concurrent /invest + MCP reader during a cold compose raises
# an unhandled TimeoutError while the owner is still healthy and progressing.
PORTFOLIO_SNAPSHOT_MEASURED_COLD_COMPOSE_REGIME_SECONDS: float = 16.28

# #728 ships the enforcement implementation dark.  A later, explicitly
# operator-approved configuration PR must change this source-controlled
# authorization before a deployment may parse an enforce mode.  Keeping this
# outside environment configuration prevents an unreviewed env edit from
# turning a new sell gate on.
_PROTECTED_QUANTITY_ENFORCE_CONFIG_APPROVED = False

# Q19 remains unevidenced. A future promotion of KIS KR amendments from the
# conservative new-order bound needs its own source-reviewed authorization;
# an environment edit must not claim that the broker is residual-quantity
# capped.
_PROTECTED_QUANTITY_KIS_KR_AMEND_BROKER_CAPPED_CONFIG_APPROVED = False


DEFAULT_KIS_API_RATE_LIMITS: ApiRateLimitMap = {
    "FHKST03010100|/uapi/domestic-stock/v1/quotations/inquire-daily-itemchartprice": {
        "rate": 20,
        "period": 1.0,
    },
    "FHPST04830000|/uapi/domestic-stock/v1/quotations/daily-short-sale": {
        "rate": 20,
        "period": 1.0,
    },
    "FHKST03010230|/uapi/domestic-stock/v1/quotations/inquire-time-dailychartprice": {
        "rate": 20,
        "period": 1.0,
    },
    # ROB-485: get_execution_strength (주식현재가 체결, tick rows)
    "FHKST01010300|/uapi/domestic-stock/v1/quotations/inquire-ccnl": {
        "rate": 20,
        "period": 1.0,
    },
    # ROB-753: batch /invest KIS fallback uses these current-price endpoints.
    # Live measurement showed same-endpoint concurrent bursts can fail most US
    # symbols, while sequential calls succeed. Keep the default process-local
    # limiter conservative; operators can override with KIS_API_RATE_LIMITS.
    "FHKST01010100|/uapi/domestic-stock/v1/quotations/inquire-price": {
        "rate": 1,
        "period": 0.2,
    },
    "HHDFS00000300|/uapi/overseas-price/v1/quotations/price": {
        "rate": 1,
        "period": 0.2,
    },
    # US daily sync is intentionally held below the KIS app-key ceiling so
    # serving traffic and other jobs retain headroom.
    "HHDFS76240000|/uapi/overseas-price/v1/quotations/dailyprice": {
        "rate": 10,
        "period": 1.0,
    },
    # hk 6661 news shadow: headline reads, one call per pass (brknews) or per
    # symbol (overseas/domestic news). Low rate keeps them far under the shared
    # appkey quota used by the trading paths.
    "FHKST01011801|/uapi/overseas-price/v1/quotations/brknews-title": {
        "rate": 2,
        "period": 1.0,
    },
    "HHPSTH60100C1|/uapi/overseas-price/v1/quotations/news-title": {
        "rate": 2,
        "period": 1.0,
    },
    "FHKST01011800|/uapi/domestic-stock/v1/quotations/news-title": {
        "rate": 2,
        "period": 1.0,
    },
    # ROB-951: mock-US buy preflight and the read-only probe use VTTS3007R.
    "VTTS3007R|/uapi/overseas-stock/v1/trading/inquire-psamount": {
        "rate": 10,
        "period": 1.0,
    },
    "TTTC8434R|/uapi/domestic-stock/v1/trading/inquire-balance": {
        "rate": 10,
        "period": 1.0,
    },
    "TTTC8001R|/uapi/domestic-stock/v1/trading/inquire-daily-ccld": {
        "rate": 10,
        "period": 1.0,
    },
    "TTTC8036R|/uapi/domestic-stock/v1/trading/inquire-psbl-rvsecncl": {
        "rate": 10,
        "period": 1.0,
    },
    # ROB-585 (absorbed by ROB-645): order TRs throttled to 8/s so batch orders
    # stay under the KIS ledger limit (EGW00215 '초당 거래건수 초과'). ROB-645
    # removes all order re-POST retries, so this pre-send wait is the only guard
    # against the rate limit — orders that still exceed it fail fast, never re-sent.
    "TTTC0012U|/uapi/domestic-stock/v1/trading/order-cash": {"rate": 8, "period": 1.0},
    "VTTC0012U|/uapi/domestic-stock/v1/trading/order-cash": {"rate": 8, "period": 1.0},
    "TTTC0011U|/uapi/domestic-stock/v1/trading/order-cash": {"rate": 8, "period": 1.0},
    "VTTC0011U|/uapi/domestic-stock/v1/trading/order-cash": {"rate": 8, "period": 1.0},
    "TTTC0013U|/uapi/domestic-stock/v1/trading/order-rvsecncl": {
        "rate": 8,
        "period": 1.0,
    },
    "VTTC0013U|/uapi/domestic-stock/v1/trading/order-rvsecncl": {
        "rate": 8,
        "period": 1.0,
    },
    "TTTT1002U|/uapi/overseas-stock/v1/trading/order": {"rate": 8, "period": 1.0},
    "VTTT1002U|/uapi/overseas-stock/v1/trading/order": {"rate": 8, "period": 1.0},
    "TTTT1006U|/uapi/overseas-stock/v1/trading/order": {"rate": 8, "period": 1.0},
    "VTTT1006U|/uapi/overseas-stock/v1/trading/order": {"rate": 8, "period": 1.0},
    "VTTT1001U|/uapi/overseas-stock/v1/trading/order": {"rate": 8, "period": 1.0},
    "TTTT1004U|/uapi/overseas-stock/v1/trading/order-rvsecncl": {
        "rate": 8,
        "period": 1.0,
    },
    "VTTT1004U|/uapi/overseas-stock/v1/trading/order-rvsecncl": {
        "rate": 8,
        "period": 1.0,
    },
}

DEFAULT_UPBIT_API_RATE_LIMITS: ApiRateLimitMap = {
    "GET /v1/accounts": {"rate": 30, "period": 1.0},
    "GET /v1/order": {"rate": 30, "period": 1.0},
    "GET /v1/orders/closed": {"rate": 30, "period": 1.0},
    "GET /v1/ticker": {"rate": 10, "period": 1.0},
}

_DEFAULT_API_RATE_LIMITS_BY_FIELD: dict[str, ApiRateLimitMap] = {
    "kis_api_rate_limits": DEFAULT_KIS_API_RATE_LIMITS,
    "upbit_api_rate_limits": DEFAULT_UPBIT_API_RATE_LIMITS,
}


def _copy_api_rate_limit_map(api_rate_limits: ApiRateLimitMap) -> ApiRateLimitMap:
    return {
        endpoint_key: dict(limit_config)
        for endpoint_key, limit_config in api_rate_limits.items()
    }


def _default_kis_api_rate_limits() -> ApiRateLimitMap:
    return _copy_api_rate_limit_map(DEFAULT_KIS_API_RATE_LIMITS)


def _default_upbit_api_rate_limits() -> ApiRateLimitMap:
    return _copy_api_rate_limit_map(DEFAULT_UPBIT_API_RATE_LIMITS)


def _parse_api_rate_limit_overrides(value: Any) -> ApiRateLimitMap:
    if value is None:
        return {}
    if isinstance(value, str):
        raw_value = value.strip()
        if not raw_value:
            return {}
        try:
            parsed = json.loads(raw_value)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid JSON for API rate limits: {exc}") from exc
        value = parsed
    if not isinstance(value, dict):
        raise ValueError("API rate limits must be a JSON object")
    if not value:
        return {}

    overrides: ApiRateLimitMap = {}
    for endpoint_key, limit_config in value.items():
        if not isinstance(limit_config, dict):
            raise ValueError(
                f"API rate limit override for '{endpoint_key}' must be a JSON object"
            )
        overrides[str(endpoint_key)] = dict(limit_config)
    return overrides


def _merge_api_rate_limits(
    defaults: ApiRateLimitMap, overrides: Any
) -> ApiRateLimitMap:
    merged = _copy_api_rate_limit_map(defaults)
    parsed_overrides = _parse_api_rate_limit_overrides(overrides)
    for endpoint_key, limit_config in parsed_overrides.items():
        merged_entry = dict(merged.get(endpoint_key, {}))
        merged_entry.update(limit_config)
        merged[endpoint_key] = merged_entry
    return merged


def _merge_api_rate_limits_for_source(defaults: ApiRateLimitMap, value: Any) -> Any:
    try:
        return _merge_api_rate_limits(defaults, value)
    except ValueError:
        return value


class _MergedApiRateLimitSource(PydanticBaseSettingsSource):
    def __init__(self, wrapped_source: PydanticBaseSettingsSource) -> None:
        super().__init__(wrapped_source.settings_cls)
        self._wrapped_source = wrapped_source

    def get_field_value(
        self, field: FieldInfo, field_name: str
    ) -> tuple[Any, str, bool]:
        return self._wrapped_source.get_field_value(field, field_name)

    def __call__(self) -> dict[str, Any]:
        source_data = dict(self._wrapped_source())
        for field_name, defaults in _DEFAULT_API_RATE_LIMITS_BY_FIELD.items():
            if field_name in self.current_state:
                source_data.pop(field_name, None)
                continue
            if field_name in source_data:
                source_data[field_name] = _merge_api_rate_limits_for_source(
                    defaults, source_data[field_name]
                )
        return source_data


def _load_settings() -> "Settings":
    settings_class = globals()["Settings"]
    loaded_settings = settings_class()
    if not isinstance(loaded_settings, Settings):
        raise TypeError("Settings bootstrap returned an unexpected object")
    return loaded_settings


@dataclass(frozen=True, slots=True)
class OrderProposalsNoticesDestination:
    """Resolved Telegram destination for auto-approve/fill/expiry notices."""

    chat_id: str | None
    message_thread_id: int | None
    configured: bool


class Settings(BaseSettings):
    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        _ = settings_cls
        return (
            init_settings,
            _MergedApiRateLimitSource(env_settings),
            _MergedApiRateLimitSource(dotenv_settings),
            file_secret_settings,
        )

    # Broker OAuth issuance stays local by default.  ``gatewayd`` makes this
    # process a Redis token consumer only; gatewayd performs provider issuance.
    # ``cache_only`` reads the shared Redis tokens and never issues.
    broker_token_issuance_mode: Literal["self", "gatewayd", "cache_only"] = "self"
    gatewayd_url: str = "http://127.0.0.1:8791"

    # KIS
    daily_indicators_refresh_enabled: bool = True
    kis_app_key: str
    kis_app_secret: str
    kis_base_url: str = "https://openapi.koreainvestment.com:9443"
    kis_access_token: str | None = None  # 최초엔 비워두고 자동 발급
    kis_account_no: str | None = None  # 계좌번호 (예: "12345678-01")

    # KIS official mock/sandbox account. Disabled by default and must be
    # explicitly configured by the runtime environment.
    kis_mock_enabled: bool = False
    kis_mock_app_key: str | None = None
    kis_mock_app_secret: str | None = None
    kis_mock_base_url: str = "https://openapivts.koreainvestment.com:29443"
    kis_mock_account_no: str | None = None
    kis_mock_access_token: str | None = None

    # KIS domestic futures/options mock account (product code 03). It has its
    # own app key/secret issued by KIS and its own token namespace — it never
    # falls back to the stock mock or live credentials.
    kis_futures_mock_app_key: str | None = None
    kis_futures_mock_app_secret: str | None = None
    kis_futures_mock_access_token: str | None = None

    kis_mock_scalping_enabled: bool = False
    kis_mock_terminal_min_sessions: int = Field(default=2, ge=2, le=20)

    # ROB-671: gate the aggressive "unsettled regular-session buy → 15:30 death"
    # expiry downgrade. Default off — a regular-session BUY keeps expected_expiry
    # at 20:00 KST (conservative). Flip to true ONLY after a live measurement
    # confirms the 15:30 death is session expiry (not a D+2 unsettled-cash cancel).
    kis_regular_buy_unsettled_expiry_1530: bool = False

    # ROB-471: US get_quote 가격 소스 선택. True → KIS 해외 현재가(HHDFS00000300)
    # primary + Yahoo fast_info fallback. False → Yahoo primary(레거시).
    # 라이브 파싱 이상 시 operator가 US_QUOTE_KIS_PRIMARY=false 로 즉시 롤백.
    us_quote_kis_primary: bool = True

    # Kiwoom Securities mock account. Disabled by default; mock-only foundation
    # added in ROB-97. Live URL is recorded so the runtime can defensively
    # reject it — no code path may target the live host in this PR.
    kiwoom_mock_enabled: bool = False
    kiwoom_mock_app_key: str | None = None
    kiwoom_mock_app_secret: str | None = None
    kiwoom_mock_account_no: str | None = None
    kiwoom_mock_base_url: str = "https://mockapi.kiwoom.com"
    kiwoom_base_url: str = "https://api.kiwoom.com"  # live disabled in this PR
    kiwoom_mock_access_token: str | None = None

    # hk 6751 KR plan-only publication and read tools.
    candidate_scoring_enabled: bool = False
    candidate_scoring_read_token: str = ""
    benchmark_capture_enabled: bool = False
    benchmark_capture_token: str = ""
    daily_plan_enabled: bool = False

    # hk 7356: registers the read-only Upbit watch-vs-executable candidate
    # snapshot MCP tool in the DEFAULT profile only. Default off.
    upbit_exec_candidates_enabled: bool = False

    # #849 NHPLUG Stage 2: registers the nh_mock_* MCP tools in the DEFAULT
    # profile only. Registration is all this flag does; every call still needs
    # NHPLUG_MOCK_ENABLED=true, a retained
    # key registry, and a fresh acct_type=03 verification before any order.
    nh_mock_mcp_enabled: bool = False

    # Kiwoom LIVE read-only market data (charts only). Disabled by default.
    # 🔴 Minimal surface on purpose: app key, app secret, and base URL ONLY.
    # No account number is exposed here — ``KiwoomLiveReadOnlyClient`` must not
    # be able to reach an account, and an AST guard forbids the live module from
    # naming ``kiwoom_account_no`` / ``KIWOOM_ACCOUNT_NO`` at all.
    # ⚠️ That combination prevents *accidental* order/account reach and makes a
    # regression statically detectable; it is not a structural impossibility
    # proof, since the account number exists in the deployment env file.
    kiwoom_live_marketdata_enabled: bool = False
    dbsec_marketdata_enabled: str = ""
    dbsec_app_key: SecretStr | None = None
    dbsec_app_secret: SecretStr | None = None
    kiwoom_live_app_key: str | None = None
    kiwoom_live_app_secret: str | None = None
    kiwoom_live_base_url: str = "https://api.kiwoom.com"

    # ROB-867: US-only Kiwoom mock namespace. Same mock host, separate
    # app_key/app_secret/account_no; never reads or falls back to KR settings.
    kiwoom_mock_us_enabled: bool = False
    kiwoom_mock_us_app_key: str | None = None
    kiwoom_mock_us_app_secret: str | None = None
    kiwoom_mock_us_account_no: str | None = None

    # ROB-908: surface Alpaca paper read/preview/confirm-gated order/ledger tools
    # in the DEFAULT profile (mock_alpaca operator session runs on DEFAULT, not a
    # separate us-paper instance). Flag-gated off by default, mirroring the
    # ROB-601/ROB-867 kiwoom-mock DEFAULT gate; the automated-submit tool stays
    # US_PAPER-only regardless (ROB-842 governance).
    alpaca_paper_default_tools_enabled: bool = False

    # Toss Securities Open API. Live-only, disabled by default. ROB-530 adds
    # read-only client support; order mutations are handled by follow-up issues.
    toss_api_enabled: bool = False
    toss_api_client_id: str | None = None
    toss_api_client_secret: SecretStr | None = None
    # Non-secret fp16 of the Toss client ID, for token-cache consumers that do
    # not issue OAuth themselves.
    toss_token_namespace_fp: str | None = None
    toss_api_account_seq: int | None = None
    toss_api_base_url: str | None = None
    # Opt-in only: local preserves the existing per-process singleton; redis
    # shares the client-scoped Toss TPS budget across worker processes.
    toss_rate_limiter_backend: Literal["local", "redis"] = "local"
    toss_live_order_mutations_enabled: bool = False

    # Q13 remains open: even after the generic enforce authorization lands,
    # Toss may not enter enforce until its sellable semantics are evidenced.
    protected_quantity_toss_sellable_verified: bool = False
    # Q19 remains open: KIS KR amendment residual-quantity semantics have not
    # been evidenced. This stays false, and true is rejected until a separate
    # operator-approved source/configuration change authorizes promotion.
    protected_quantity_kis_kr_amend_broker_capped_verified: bool = False
    # ROB-728 — operator-declared long-term quantity floors.  The three modes
    # intentionally exist per account scope, but this implementation PR only
    # permits off and shadow in a deployment.  Enforcement is code-complete
    # for test injection yet structurally unreachable until a separately
    # approved source/configuration change authorizes it.
    protected_quantity_mode_kis_live: Literal["off", "shadow", "enforce"] = "off"
    protected_quantity_mode_toss_live: Literal["off", "shadow", "enforce"] = "off"
    protected_quantity_mode_upbit_live: Literal["off", "shadow", "enforce"] = "off"
    # #943 — kill switch for rule-executed P changes (doc 8274 section 7):
    # an authoritative buy fill raises an already-declared P to the fresh broker
    # holding, and a holding below P lowers P to the holding.  Default off: with
    # it off no head is read, no broker is read, and no revision is written.
    protected_position_auto_follow_enabled: bool = False

    # ROB-866: gate for the scheduleless Toss manual-activity sweep TaskIQ task.
    # Default off — the sweep runs manually (dry_run MCP tool) first; recurrence is
    # a separate decision after manual reps. Only gates the auto-run task; the MCP
    # tool itself is operator-driven and gated by TOSS_API_ENABLED for reads.
    toss_manual_activity_sweep_enabled: bool = False

    # ROB-701/ROB-828: Redis cache-aside for the per-symbol Toss sellable-
    # quantity fanout on /invest home, account-panel, and MCP holdings.
    # Successful sell mutations and confirmed fills invalidate the symbol.
    # enabled=False => cache always misses => fanout-every-load.
    toss_sellable_cache_enabled: bool = True
    toss_sellable_cache_ttl_seconds: float = 600.0

    # ROB-1310: process-shared holdings read model.  This cache never contains
    # sellable quantities; order paths always perform a fresh broker preflight.
    toss_portfolio_snapshot_cache_enabled: bool = True
    toss_portfolio_snapshot_cache_ttl_seconds: float = 5.0
    toss_portfolio_snapshot_cache_lock_ttl_seconds: float = 10.0
    toss_portfolio_snapshot_cache_wait_seconds: float = 3.0

    # ROB-1310: composed whole-portfolio read model.  Its Redis namespace is
    # separate from the narrower Toss positions/cash snapshot above.
    #
    # BLOCKER-2: portfolio_snapshot_cache_wait_seconds + the ~1.0s lease
    # cushion must clear PORTFOLIO_SNAPSHOT_MEASURED_COLD_COMPOSE_REGIME_SECONDS
    # (the ticket's own measured 14.36-16.28s cold-compose regime), not just
    # be "a bit bigger than the old 3.0s". 20.0s leaves headroom above the
    # measured p95 without inheriting an unbounded wait — the hard bound
    # still fires (typed, sanitized) for a genuinely hung owner.
    portfolio_snapshot_cache_enabled: bool = True
    portfolio_snapshot_cache_ttl_seconds: float = 5.0
    portfolio_snapshot_cache_lock_ttl_seconds: float = 10.0
    portfolio_snapshot_cache_wait_seconds: float = 20.0

    # ROB-710: per-market layer-order flip for /invest batch current-price reads.
    # False (default) => today's KIS → Toss → snapshot order, byte-identical.
    # True => TOSS batch → KIS per-symbol → snapshot (reserve KIS app-key TPS for
    # OHLCV/US-intraday/live-orders; Toss MARKET_DATA batch stayed up through the
    # 2026-07-04 KIS maintenance). Data gate CLEARED 2026-07-06: ROB-709 A/B go bars
    # passed BOTH markets (KR 0-tick exact; US median 0 bps / max ~1.45 bps) and
    # ROB-708 (US live-last endpoint) is merged. Remaining discipline is canary
    # sequencing: flip KR first, observe, then US — both shipped False. Instantly
    # revertible: set back to False and the next /invest load is KIS-first again.
    invest_quotes_toss_first_kr: bool = False
    invest_quotes_toss_first_us: bool = False

    # ROB-576 — Toss fill notifications are inert until explicitly enabled by
    # the operator. Toss auto-reconcile gates live with the task flags below.
    toss_fill_notify_enabled: bool = False
    toss_approval_hash_mode: str = "optional"  # off | optional | warn | required

    # ROB-653 P6-B — kis_live/crypto place-order approval-hash enforcement level.
    # off | optional | warn | required. optional = no behavior change.
    order_approval_hash_mode: str = "optional"

    # ROB-668 — session-aware NXT order preflight rollout level.
    # off | optional | warn | required. Default warn-first: preview always warns,
    # place blocks a live send only when set to 'required'.
    toss_nxt_preflight_mode: str = "warn"

    # KIS WebSocket
    kis_ws_is_mock: bool = False  # Mock 모드 (테스트용)
    kis_ws_hts_id: str = ""  # HTS ID (WebSocket 인증용)
    kis_ws_reconnect_delay_seconds: int = 5  # 재연결 대기 시간 (초)
    kis_ws_max_reconnect_attempts: int = 10  # 최대 재연결 시도 횟수
    kis_ws_ping_interval: int = 30  # Ping 전송 간격 (초)
    kis_ws_ping_timeout: int = 10  # Ping 응답 대기 시간 (초)
    # ROB-321: read-only quote WS daemon/smoke gate (default off).
    kis_mock_scalping_ws_enabled: bool = False
    # ROB-321 PR4b: per-run order-mutation gate for the scalping daemon. Without
    # it the daemon dry-runs (preview only, no mock order, no ledger write).
    kis_mock_scalping_ws_confirm: bool = False
    # Master capability gate for the remaining Binance Demo scalping surfaces
    # (ROB-907 read-only ledger status tool; ROB-844 root-reservation
    # reconcile task). The scheduler/executor/LLM-decision auto-order
    # orchestration lane that also read this flag was removed (ROB-1147).
    binance_demo_scalping_enabled: bool = False
    # ROB-845 — isolated canonical Binance Demo / Alpaca Paper experiment
    # façade. The dedicated MCP profile must remain physically absent unless
    # the operator opts in; startup also requires MCP bearer authentication.
    PAPER_EXECUTION_ENABLED: bool = False
    # ROB-849 — immutable BTC/ETH cohort scheduler. Disabled means the TaskIQ
    # label is absent; direct task calls audit recoverable claims before returning.
    PAPER_COHORT_ENABLED: bool = False
    PAPER_COHORT_CRON: str = "* * * * *"
    # ROB-848 — authenticated caller id -> validation role. Empty/unmapped is
    # intentionally fail-closed; caller-owned payload roles are never accepted.
    PAPER_VALIDATION_ACTOR_ROLES: dict[str, str] = Field(default_factory=dict)
    # Bound to the authenticated PAPER_EXECUTION bearer token at the process
    # composition boundary. Never derive this principal from a caller header.
    PAPER_VALIDATION_AUTHENTICATED_ACTOR_ID: str = ""

    # KIS Rate Limiting (HTTP API)
    kis_rate_limit_rate: int = 19  # 초당 최대 요청 수 (안전 마진으로 20-1)
    kis_rate_limit_period: float = 1.0  # 윈도우 기간 (초)

    # KIS Per-API Rate Limits (JSON map: "TR_ID|/path" -> {"rate": int, "period": float})
    kis_api_rate_limits: Annotated[ApiRateLimitMap, NoDecode] = Field(
        default_factory=_default_kis_api_rate_limits
    )

    # Upbit Rate Limiting (HTTP API)
    upbit_rate_limit_rate: int = 10  # 초당 최대 요청 수
    upbit_rate_limit_period: float = 1.0  # 윈도우 기간 (초)

    # Upbit Per-API Rate Limits (JSON map: "METHOD /path" -> {"rate": int, "period": float})
    upbit_api_rate_limits: Annotated[ApiRateLimitMap, NoDecode] = Field(
        default_factory=_default_upbit_api_rate_limits
    )

    upbit_ohlcv_cache_enabled: bool = True
    upbit_public_read_model_cache_enabled: bool = True
    upbit_ohlcv_cache_max_days: int = 400
    upbit_ohlcv_cache_lock_ttl_seconds: int = 10
    yahoo_ohlcv_cache_enabled: bool = True
    yahoo_ohlcv_cache_max_days: int = 400
    yahoo_ohlcv_cache_lock_ttl_seconds: int = 10
    kis_ohlcv_cache_enabled: bool = True
    kis_ohlcv_cache_max_days: int = 400
    kis_ohlcv_cache_max_hours: int = 400 * 24
    kis_ohlcv_cache_lock_ttl_seconds: int = 10

    # ROB-638: fetch-layer Redis cache for the slowly-changing analyze provider
    # fetches (KR naver snapshot, US yfinance bundle, US finnhub profile).
    # Default on in production; forced off in tests (tests/conftest.py) so no
    # test can touch a real Redis unless it explicitly patches the cache client.
    analyze_fetch_cache_enabled: bool = True

    # ROB-688: bound the get_sector_peers KR peer fanout so the concurrent burst
    # to m.stock.naver.com stops tripping Naver server-side throttling.
    naver_peer_fetch_concurrency: int = 5
    naver_peer_fetch_timeout_seconds: float = 5.0

    # ROB-688: short-TTL fail-open Redis cache for the get_sector_peers KR
    # /basic+/integration bundle and the sector page. Intraday staleness of
    # current_price/change_pct up to the TTL is acceptable for a comparison tool.
    naver_peer_cache_enabled: bool = True
    naver_peer_cache_ttl_seconds: int = 600

    # API Rate Limit Retry Settings (429 handling)
    api_rate_limit_retry_429_max: int = 2  # 429 에러 시 최대 재시도 횟수
    api_rate_limit_retry_429_base_delay: float = 0.2  # 지수 백오프 기본 대기 시간 (초)

    # ROB-699: per-process in-process circuit breaker for KIS transport connect
    # failures (e.g. KIS maintenance). Closed = pure passthrough; open = fail-fast
    # so /invest KIS→Toss fallbacks fire in ~0ms instead of burning the connect
    # timeout on every call. Default ON; False = complete no-op.
    kis_circuit_breaker_enabled: bool = True
    kis_circuit_breaker_failure_threshold: int = (
        5  # consecutive connect-failures -> open
    )
    kis_circuit_breaker_cooldown_seconds: int = (
        45  # open -> half-open cooldown (monotonic s)
    )
    # Telegram
    telegram_token: str | None = None
    telegram_chat_id: str | None = None
    telegram_chat_ids_str: str | None = None

    # Discord Webhooks
    discord_webhook_us: str | None = None
    discord_webhook_kr: str | None = None
    discord_webhook_crypto: str | None = None
    discord_webhook_alerts: str | None = None

    # ROB-99 — crypto pending-order reminders
    crypto_pending_order_alert_enabled: bool = False
    crypto_pending_order_alert_channel_id: str = "1500719153508515870"
    crypto_pending_order_failure_channel_id: str = "1500722535678083102"
    crypto_pending_order_alert_webhook_url: str | None = None
    crypto_pending_order_failure_webhook_url: str | None = None
    crypto_pending_order_discord_bot_token: SecretStr | None = None

    # Strategy
    top_n: int = 30
    drop_pct: float = -3.0  # '-3'은 -3 %
    # Scheduler
    cron: str = "0 * * * *"  # 매시 정각

    # ROB-26 — research-run refresh schedules
    research_run_refresh_enabled: bool = False
    research_run_refresh_user_id: int | None = None
    research_run_refresh_market_hours_only: bool = True

    # ROB-208 — market events rolling scheduler + activation gate
    market_events_ingest_commit_enabled: bool = False
    market_events_rolling_window_days_back: int = 7
    market_events_rolling_window_days_forward: int = 60
    market_events_rolling_window_max_partitions_per_run: int = 90

    @property
    def telegram_chat_ids(self) -> list[str]:
        """Return configured Telegram chat IDs.

        `TELEGRAM_CHAT_IDS_STR` supports comma-separated multi-chat delivery.
        `TELEGRAM_CHAT_ID` remains supported as the legacy single-chat form.
        """
        if self.telegram_chat_ids_str:
            return [
                chat_id.strip()
                for chat_id in self.telegram_chat_ids_str.split(",")
                if chat_id.strip()
            ]
        if not self.telegram_chat_id:
            return []
        return [self.telegram_chat_id.strip()]

    @field_validator("research_run_refresh_user_id", mode="before")
    @classmethod
    def _parse_optional_user_id(cls, v: Any) -> int | None:
        if v == "" or v is None:
            return None
        return int(v)

    @field_validator("kis_api_rate_limits", "upbit_api_rate_limits", mode="before")
    @classmethod
    def parse_api_rate_limits(cls, v: Any) -> ApiRateLimitMap:
        return _parse_api_rate_limit_overrides(v)

    @field_validator(
        "toss_approval_hash_mode",
        "order_approval_hash_mode",
        "toss_nxt_preflight_mode",
        mode="before",
    )
    @classmethod
    def _validate_approval_hash_mode(cls, v: Any) -> str:
        # ROB-659: fail-loud on an out-of-enum approval-hash mode. Without this,
        # a typo (e.g. "requird") passes ``mode != "off"`` at the read sites but
        # matches neither the "required" nor "warn" branch, silently degrading to
        # optional-level behavior — a safety-adjacent footgun for P6 rollout.
        # Case/whitespace are normalized so the exact-string comparisons downstream
        # ("off"/"required"/"warn") can't be defeated by "Required" / " required ".
        allowed = {"off", "optional", "warn", "required"}
        normalized = v.strip().lower() if isinstance(v, str) else v
        if normalized not in allowed:
            raise ValueError(
                f"approval hash mode must be one of {sorted(allowed)}, got {v!r}"
            )
        return normalized

    @field_validator(
        "protected_quantity_mode_kis_live",
        "protected_quantity_mode_toss_live",
        "protected_quantity_mode_upbit_live",
        mode="before",
    )
    @classmethod
    def _validate_protected_quantity_mode(cls, value: Any, info: ValidationInfo) -> str:
        normalized = value.strip().lower() if isinstance(value, str) else value
        allowed = {"off", "shadow", "enforce"}
        if normalized not in allowed:
            raise ValueError(
                "protected quantity mode must be one of off, shadow, enforce"
            )
        if (
            info.field_name == "protected_quantity_mode_toss_live"
            and normalized == "enforce"
            and not bool(info.data.get("protected_quantity_toss_sellable_verified"))
        ):
            raise ValueError(
                "protected_quantity_mode_toss_live=enforce requires "
                "PROTECTED_QUANTITY_TOSS_SELLABLE_VERIFIED=true"
            )
        if normalized == "enforce" and not _PROTECTED_QUANTITY_ENFORCE_CONFIG_APPROVED:
            raise ValueError(
                "protected quantity enforce is unavailable until a separately "
                "operator-approved configuration change"
            )
        return normalized

    @field_validator("protected_quantity_kis_kr_amend_broker_capped_verified")
    @classmethod
    def _validate_kis_kr_amend_broker_capped_verification(cls, value: bool) -> bool:
        if value and not _PROTECTED_QUANTITY_KIS_KR_AMEND_BROKER_CAPPED_CONFIG_APPROVED:
            raise ValueError(
                "protected KIS KR broker-capped amendment promotion is unavailable "
                "until a separately operator-approved configuration change"
            )
        return value

    def get_redis_url(self) -> str:
        """Redis 연결 URL 생성"""
        if self.redis_url:
            # 사용자가 직접 redis_url을 설정한 경우
            return self.redis_url

        # 개별 설정으로부터 URL 생성
        protocol = "rediss://" if self.redis_ssl else "redis://"
        auth_part = ""
        if self.redis_password:
            auth_part = f":{self.redis_password}@"

        url = (
            f"{protocol}{auth_part}{self.redis_host}:{self.redis_port}/{self.redis_db}"
        )
        return url

    opendart_api_key: str
    opendart_daily_request_budget: int = 18000
    DATABASE_URL: str
    upbit_access_key: str
    upbit_secret_key: str

    # Bithumb research collectors use optional read-only credentials.
    bithumb_api_key: SecretStr = SecretStr("")
    bithumb_api_secret: SecretStr = SecretStr("")

    # Finnhub API (optional - for news and fundamentals)
    finnhub_api_key: str | None = None

    # ROB-434 — US market_valuation Finnhub fallback (field-fill). When ON and
    # FINNHUB_API_KEY is set, default_valuation_fetcher backfills valuation fields
    # yahoo .info left null (operator "ROE rows 0") from company_basic_financials.
    # Default False → inert until an operator enables it. No key → also inert.
    market_valuation_finnhub_fallback_enabled: bool = False

    # WiseFn KR earnings calendar (ROB-171)
    # Default False until the upstream contract is confirmed; CI never calls live.
    wisefn_earnings_enabled: bool = False

    # SEC EDGAR collector (hk 6407). SEC fair access requires a declared
    # User-Agent on every request; empty refuses all requests before any
    # network call. The operator sets the value — never commit a personal
    # name or email into code, tests, fixtures, or docs.
    sec_edgar_user_agent: str = ""

    # ROB-204 — Prefect/manual US screener snapshot writes stay dry-run unless explicitly enabled.
    invest_screener_snapshots_commit_enabled: bool = False

    # ROB-449 — get_retail_sentiment live Naver 종목토론 fetch is OFF by default. The source
    # is a ToS-sensitive UGC surface; the tool returns status="disabled" until an operator
    # explicitly enables it after a ToS/endpoint review. Aggregate counts only (never raw text).
    retail_sentiment_live_enabled: bool = False

    # ROB-595: 비공식 토스 컨슈머 API (wts-info-api) 신호 — ToS 리뷰 전까지 비활성
    toss_consumer_signals_enabled: bool = False

    # #1120 — records-only quotes:toss stream consumer (Q-109 = A shadow).
    # Default off: the resident TaskIQ task returns without consuming until
    # an operator sets this. No scheduler/unit ever registers it.
    quotes_toss_consumer_enabled: bool = False

    # ROB-281 — Gates cron registration for KR/US screener snapshot scheduled refreshes.
    # When False, scheduled tasks remain defined as broker tasks (so operators can still
    # kick them manually via ``taskiq kick``) but no cron entries are registered. Pairs
    # with ``invest_screener_snapshots_commit_enabled`` (the DB write gate) so the
    # production rollout can move schedule → dry-run-on-cron → commit-on-cron in stages.
    invest_screener_schedule_enabled: bool = False

    # ROB-438 — recurring schedulers for the valuation + investor-flow snapshots
    # (the other inputs the screener depends on). Same double-gate as invest_screener:
    # *_schedule_enabled registers cron (default off → manual kick only); *_commit_enabled
    # allows DB writes (default off → dry-run-on-cron). Operator flips both to activate.
    market_valuation_schedule_enabled: bool = False
    market_valuation_snapshots_commit_enabled: bool = False
    investor_flow_schedule_enabled: bool = False
    investor_flow_snapshots_commit_enabled: bool = False

    # ROB-222 — Naver momentum/theme event snapshot writes stay dry-run unless explicitly enabled.
    invest_momentum_events_commit_enabled: bool = False
    invest_momentum_events_scheduler_enabled: bool = False
    invest_momentum_events_scheduler_cron: str = "*/10 9-15 * * 1-5"
    invest_momentum_events_scheduler_page_size: int = 50
    invest_momentum_events_scheduler_trade_types: str = "KRX,NXT"
    invest_momentum_events_scheduler_order_types: str = "up,quantTop,priceTop,searchTop"

    # KRX (한국거래소) 정보데이터시스템
    krx_member_id: str | None = None
    krx_password: str | None = None

    # Upbit 매수 설정
    upbit_buy_amount: int = 10000  # 분할 매수 금액 (기본 10만원)
    upbit_min_krw_balance: int = upbit_buy_amount + 5000  # 최소 KRW 잔고 (기본 10만원)

    # Redis 설정
    redis_url: str | None = None  # .env에서 설정하거나 None으로 두면 개별 설정 사용
    redis_host: str = "localhost"
    redis_port: int = 6381
    redis_db: int = 0
    redis_password: str | None = None
    redis_ssl: bool = False

    # Redis 연결 풀 설정
    # ROB-469 PR2: widened from 10 — a tight shared ceiling caused pool contention
    # when several MCP tool fan-outs ran at once.
    redis_max_connections: int = 20
    redis_socket_timeout: int = 5
    redis_socket_connect_timeout: int = 5

    # Sentry
    SENTRY_DSN: str = ""
    SENTRY_ENVIRONMENT: str | None = None
    SENTRY_TRACES_SAMPLE_RATE: float = 1.0
    SENTRY_PROFILES_SAMPLE_RATE: float = 1.0
    # ROB-1305: default-off. PII/prompt capture is opt-in via env, not repo default.
    SENTRY_SEND_DEFAULT_PII: bool = False
    SENTRY_ENABLE_LOG_EVENTS: bool = True
    SENTRY_MCP_INCLUDE_PROMPTS: bool = False
    SENTRY_DEBUG: bool = False

    # Monitoring test route exposure
    EXPOSE_MONITORING_TEST_ROUTES: bool = False

    # External AI agent gateway integration (formerly OpenClaw)
    AGENT_GATEWAY_URL: str = "http://localhost:18789/hooks/agent"
    AGENT_GATEWAY_TOKEN: str = ""
    AGENT_GATEWAY_CALLBACK_TOKEN: str = ""  # shared secret for inbound callback auth
    AGENT_GATEWAY_CALLBACK_URL: str = "http://localhost:8000/api/v1/agent/callback"
    AGENT_GATEWAY_SCREENER_CALLBACK_URL: str = (
        "http://localhost:8000/api/screener/callback"
    )
    AGENT_GATEWAY_ENABLED: bool = False

    # Hermes review-trigger notification (ROB-265 Plan 4). Replaces the
    # agent-gateway watch-alert delivery for ``investment_watch_events``.
    # When ``HERMES_ENABLED`` is False the client skips the HTTP call and
    # returns ``status='skipped'`` — useful for tests and disabled-env runs.
    HERMES_WEBHOOK_URL: str = "http://localhost:18790/hooks/review-trigger"
    HERMES_TOKEN: str = ""
    HERMES_ENABLED: bool = False

    # ROB-566: watch 트리거 알림 전송 수단. "hermes_webhook"(default, 현행 Prefect
    # 수신기로 HTTP POST) | "python_direct"(in-process TradeNotifier 렌더, ROB-558 체결과 동형).
    WATCH_NOTIFY_TRANSPORT: Literal["hermes_webhook", "python_direct"] = (
        "hermes_webhook"
    )

    # ROB-337 Slice 2 — watch validity review job. Default off; the task and
    # CLI are scheduleless / dry-run-default even when this is set.
    WATCH_VALIDITY_REVIEW_ENABLED: bool = False
    # ROB-971: scheduleless TaskIQ expiry sweep. Enable only after manual
    # operator reps; recurring scheduling remains a separate decision.
    watch_expire_sweep_enabled: bool = False

    # MCP caller identity fallback for non-HTTP/manual runs
    mcp_caller_agent_id_fallback: str | None = Field(
        default=None,
        validation_alias="MCP_CALLER_AGENT_ID",
    )

    DAILY_SCAN_ENABLED: bool = False
    DAILY_SCAN_CRASH_THRESHOLD: float = 0.05
    DAILY_SCAN_CRASH_HOLDING_THRESHOLD: float = 0.04
    DAILY_SCAN_CRASH_TOP10_THRESHOLD: float = 0.06
    DAILY_SCAN_CRASH_TOP30_THRESHOLD: float = 0.08
    DAILY_SCAN_CRASH_TOP50_THRESHOLD: float = 0.10
    DAILY_SCAN_CRASH_TOP100_THRESHOLD: float = 0.2
    DAILY_SCAN_CRASH_TOP_RANK_LIMIT: int = 50
    DAILY_SCAN_CRASH_NEAR_MISS_RATIO: float = 0.8
    DAILY_SCAN_RSI_OVERBOUGHT: float = 70.0
    DAILY_SCAN_RSI_OVERSOLD: float = 35.0
    DAILY_SCAN_FNG_LOW: int = 10
    DAILY_SCAN_FNG_HIGH: int = 80
    DAILY_SCAN_TOP_COINS_COUNT: int = 30

    # JWT Authentication settings
    SECRET_KEY: str
    ALGORITHM: Literal["HS256", "HS384", "HS512"] = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7
    SESSION_BLACKLIST_FAIL_SAFE: bool = True
    SESSION_BLACKLIST_DB_FALLBACK: bool = True

    PUBLIC_API_PATHS: Annotated[list[str], NoDecode] = []

    # news-ingestor machine-to-machine bulk ingest authentication
    NEWS_INGESTOR_INGEST_TOKEN: str = ""
    NEWS_INGESTOR_INGEST_TOKEN_HEADER: str = "X-News-Ingestor-Token"

    # research-reports machine-to-machine bulk ingest authentication
    RESEARCH_REPORTS_INGEST_TOKEN: str = ""
    RESEARCH_REPORTS_INGEST_TOKEN_HEADER: str = "X-Research-Reports-Ingest-Token"
    RESEARCH_REPORTS_FRESHNESS_MAX_AGE_HOURS: int = 24
    RESEARCH_REPORTS_INGEST_COMMIT_ENABLED: bool = False

    RETRO_API_ENABLED: bool = False
    RETRO_API_READ_TOKEN: str = ""
    HOLDINGS_READ_ENABLED: bool = False
    HOLDINGS_REFRESH_ENABLED: bool = False

    # ROB-491 — external news-relevance judgment job surface. Same prefix-token
    # shape as the Hermes branch; gates the whole
    # ``/trading/api/news-relevance/*`` family (pending read + judgment
    # ingest). Unset → all endpoints respond ``403 "token not configured"``.
    NEWS_RELEVANCE_INGEST_TOKEN: str = ""
    NEWS_RELEVANCE_INGEST_TOKEN_HEADER: str = "X-News-Relevance-Ingest-Token"
    # ROB-506 — TaskIQ async judgment worker for symbol_news_relevance
    # pending rows. Default-off: get_news never enqueues and commit-mode
    # task runs return "disabled" until the operator flips the flag. The
    # webhook is the external Hermes-compatible judgment boundary — no
    # in-process LLM provider, no OpenRouter credential in this repo.
    # Distinct namespace from HERMES_* (notification) and
    # NEWS_RELEVANCE_INGEST_* (inbound token) on purpose.
    NEWS_RELEVANCE_ASYNC_JUDGMENT_ENABLED: bool = False
    NEWS_RELEVANCE_JUDGMENT_WEBHOOK_URL: str = ""
    NEWS_RELEVANCE_JUDGMENT_TOKEN: str = ""
    NEWS_RELEVANCE_JUDGMENT_TIMEOUT_S: float = 120.0
    NEWS_RELEVANCE_JUDGMENT_BATCH_LIMIT: int = 50
    # ROB-916 — default-disabled gate for scripts/backfill_news_related_symbols.py.
    # Read-only DB access + additive news_article_related_symbols inserts only
    # (never touches symbol_news_relevance excluded/pending state); the gate
    # exists so the script can't run against a target DB unattended even in
    # --dry-run.
    NEWS_RELATED_SYMBOLS_BACKFILL_ENABLED: bool = False

    # ROB-510 — Finnhub news fetch reliability (per-attempt timeout + bounded retry)
    FINNHUB_NEWS_TIMEOUT_S: float = 8.0
    FINNHUB_NEWS_MAX_ATTEMPTS: int = 3

    # ROB-1384 — Finnhub earnings calendar fetch reliability
    # (per-attempt timeout + bounded retry, same shape as ROB-510 news)
    # gt=0 / ge=1 surface degenerate values at settings build time (S3).
    FINNHUB_EARNINGS_TIMEOUT_S: Annotated[float, Field(gt=0.0, allow_inf_nan=False)] = (
        8.0
    )
    FINNHUB_EARNINGS_MAX_ATTEMPTS: Annotated[int, Field(ge=1)] = 3

    # ROB-211 execution ledger ships inert; commit/backfill activation is a separate approval-gated ops change.
    EXECUTION_LEDGER_COMMIT_ENABLED: bool = False

    # fillwire P0 — token-authed execution-ledger HTTP ingest + reconnect
    # reconcile trigger. Same machine-token shape as the research-reports /
    # Hermes branches: unset token (or unset header name) is fail-closed 403,
    # a wrong token is 401. Never log or echo the value.
    BINANCE_LIVE_FILLS_INGEST_ENABLED: str = ""
    BINANCE_LIVE_FILLS_INGEST_TOKEN: str = ""
    BINANCE_USDM_LIVE_PILOT_ACCOUNT_FINGERPRINT: str = ""
    EXECUTION_LEDGER_INGEST_TOKEN: str = ""
    EXECUTION_LEDGER_INGEST_TOKEN_HEADER: str = "X-Execution-Ledger-Ingest-Token"
    TOSS_ORDER_DONE_BOOKING_ENABLED: bool = False
    # Reconnect-trigger dedupe window (process-local, monotonic). A second
    # reconnect call for the same market inside this window is answered
    # ``deduped`` instead of re-entering the reconcile kernel.
    EXECUTION_LEDGER_RECONCILE_TRIGGER_DEDUPE_SECONDS: float = 60.0

    # ROB-1461 — HTTP route for the E1 intent gateway. It is served only by its
    # standalone loopback process, never by app.main (see the runbook
    # docs/runbooks/execution-intent-gateway.md). Off means every path answers 404
    # before any DB access. An unset
    # token is 403 and a wrong one is 401. Never log or echo the value.
    # EXECUTION_INTENT_GATEWAY_ENABLED is the separate E1 gate, read from the
    # process environment by IntentGateway.
    EXECUTION_INTENT_GATEWAY_ROUTE_ENABLED: bool = False
    EXECUTION_INTENT_GATEWAY_TOKEN: str = ""
    EXECUTION_INTENT_GATEWAY_TOKEN_HEADER: str = "X-Execution-Intent-Gateway-Token"

    # fillwire P0 — websocket monitor ledger sink switch. ``db`` (default)
    # keeps the pre-existing direct service-layer write; ``http`` posts the
    # same normalized ``ExecutionLedgerUpsert`` to the localhost ingest API.
    # HTTP failures are queued (bounded) and retried, then fail **open** to
    # the direct DB path so a fill is never dropped.
    WS_LEDGER_SINK: str = "db"
    WS_LEDGER_SINK_URL: str = (
        "http://127.0.0.1:8000/trading/api/execution-ledger/fills/ingest"
    )
    WS_LEDGER_SINK_TIMEOUT_SECONDS: float = 3.0
    WS_LEDGER_SINK_MAX_QUEUE: int = 200
    WS_LEDGER_SINK_MAX_ATTEMPTS: int = 3

    # ROB-404 — kis_mock execution-event consumer + periodic reconcile.
    # Default off: the consumer runs reconcile in dry-run preflight and the
    # periodic taskiq task returns paused until an operator flips these.
    KIS_MOCK_RECONCILE_ON_EXECUTION_ENABLED: bool = False
    KIS_MOCK_RECONCILE_PERIODIC_ENABLED: bool = False

    # ROB-844 — scheduleless Binance Demo abandoned-reservation reconcile.
    # The canonical ``binance_demo_scalping_enabled`` master above and the
    # reconcile gate must both be enabled. Do not duplicate the case-insensitive
    # BINANCE_DEMO_SCALPING_ENABLED alias here. Broker reads stay dry-run until
    # the independent confirm gate is enabled; candidates younger than one hour
    # are never queried.
    BINANCE_DEMO_RESERVATION_RECONCILE_ENABLED: bool = False
    BINANCE_DEMO_RESERVATION_RECONCILE_CONFIRM: bool = False
    BINANCE_DEMO_RESERVATION_RECONCILE_MIN_AGE_SECONDS: int = 3600

    # ROB-475 / ROB-574 — paused periodic auto-reconcile for KIS live KR orders.
    # Default off; operator flips + adds recurrence outside this repo.
    # ROB-487 adds a second default-off gate: flipping only the legacy flag
    # is no longer enough — a deployment must carry the fail-closed reconcile
    # semantics AND pass the safety review before unattended booking runs.
    KIS_LIVE_AUTO_RECONCILE_ENABLED: bool = False
    KIS_LIVE_AUTO_RECONCILE_SAFETY_REVIEW_PASSED: bool = False

    # ROB-574 — paused periodic auto-reconcile for Toss live KR/US orders.
    # Default off and scheduleless in this repo. Recurrence belongs to the
    # operator automation layer; unattended booking requires both gates.
    TOSS_LIVE_AUTO_RECONCILE_ENABLED: bool = False
    TOSS_LIVE_AUTO_RECONCILE_SAFETY_REVIEW_PASSED: bool = False

    # ROB-1050 — paused periodic auto-reconcile for US (KIS) and Crypto (Upbit) live orders.
    # Default off and scheduleless in this repo. Operator flips and adds recurrence.
    LIVE_AUTO_RECONCILE_ENABLED: bool = False
    LIVE_AUTO_RECONCILE_DRY_RUN: bool = True

    # hk 4179: terminal-only unattended reconciliation, independently disabled.
    KIS_US_TERMINAL_AUTO_RECONCILE_ENABLED: bool = False
    TOSS_TERMINAL_AUTO_RECONCILE_ENABLED: bool = False

    # hk 11186: Upbit full live fill booking, independently disabled.
    UPBIT_LIVE_AUTO_RECONCILE_ENABLED: bool = False

    # ROB-757 — Toss REST fill poller. Default off; read-only broker scan plus
    # evidence-gated local booking only after operator activation.
    TOSS_FILL_POLL_ENABLED: bool = False
    TOSS_FILL_POLL_CRON: str = "*/2 * * * *"
    TOSS_FILL_POLL_LOOKBACK_DAYS: int = 7
    TOSS_FILL_POLL_CLOSED_PAGE_CAP: int = 20
    TOSS_FILL_POLL_RECONCILE_LIMIT: int = 100
    TOSS_FILL_POLL_MARKET_GATE_ENABLED: bool = True
    # #137 Phase 0 — independently armed, scheduleless artifact event loop.
    # This does not inherit any existing execution, fill-poll, or watch gate.
    FILL_WATCH_CONTEXT_EVENT_LOOP_ENABLED: bool = False
    # ROB-402 — watch auto_execute_mock. Default off: the merged PR is inert
    # (no real mock orders) until an operator flips this.
    WATCH_AUTO_EXECUTE_MOCK_ENABLED: bool = False
    # ROB-405 Slice A — mock roundtrip → trade_journal bridge. Default off:
    # no journals are created until an operator flips this.
    MOCK_ROUNDTRIP_JOURNAL_BRIDGE_ENABLED: bool = False
    # ROB-405 Slice B — auto journal verdict. Default off.
    JOURNAL_VERDICT_AUTO_ENABLED: bool = False
    # ROB-405 Slice C — journal counterfactual sync. Default off.
    JOURNAL_COUNTERFACTUAL_ENABLED: bool = False
    # ROB-405 Slice E — watch follow-up report-item link. Default off.
    WATCH_FOLLOW_UP_LINK_ENABLED: bool = False

    # ROB-269 Phase 2 — gates BOTH the 4 MCP snapshot tools AND the
    # /trading/api/investment-snapshots/* GET router. Default off: code is
    # importable but unreachable from caller surfaces until flipped post-merge.
    # See docs/superpowers/plans/2026-05-19-rob-269-phase-2-mcp-api.md §2.
    INVESTMENT_SNAPSHOTS_MCP_ENABLED: bool = False
    # ROB-838 — frozen analysis evidence create/read MCP surface. Default off;
    # disabled tools are physically absent from every MCP profile.
    ANALYSIS_SNAPSHOT_BUNDLES_MCP_ENABLED: bool = False
    # ROB-459 P3 — context_get(draft_policy="advisory_only")에서 baseline으로 admit할
    # advisory 프로필을 운영자가 확장(default {HERMES_ADVISOR, CLAUDE_ADVISOR}와 UNION).
    # 빈 값이면 기본만. 스모크/테스트 프로필은 명시하지 않는 한 제외(fail-closed).
    INVESTMENT_ADVISORY_DRAFT_PROFILES: Annotated[list[str], NoDecode] = []
    # ROB-800 — allowlist of MCP caller agent ids permitted to place a
    # sanctioned loss_cut exit intent. Default = single Trader agent
    # (backcompat with prior implicit policy).
    LOSS_CUT_ALLOWED_AGENT_IDS: Annotated[list[str], NoDecode] = [
        "6b2192cc-14fa-4335-b572-2fe1e0cb54a7"
    ]
    # ROB-269 Phase 3 — gates service-side stale-gate enforcement on report
    # ingestion when account_scope='kis_live' + snapshot_bundle_uuid present.
    # DB CHECK ck_investment_reports_no_published_on_hard_stale is always live
    # (not flag-gated) — this flag only controls the pre-DB rejection layer.
    # See docs/superpowers/plans/2026-05-19-rob-269-phase-3-report-generator.md §5.
    ACTION_REPORT_BUNDLE_BASED_GENERATION_ENABLED: bool = False
    # ROB-269 Phase 4 — scaffold only. NOT wired in Phase 4: there is no
    # HTTP endpoint exposing this flag to the SPA and the frontend chip
    # does NOT read it. The /invest SnapshotBundleFreshnessChip renders
    # on data-presence (``snapshotFreshnessSummary != null`` on the
    # InvestmentReport response) instead. The default-off semantic is
    # achieved upstream: Phase 3's
    # ``ACTION_REPORT_BUNDLE_BASED_GENERATION_ENABLED`` is also default
    # off, so reports do not carry snapshot metadata, which keeps the
    # chip absent. This flag is reserved for future bundle-aware UI
    # surfaces that legitimately need a runtime per-user toggle (e.g. an
    # A/B) — wiring an endpoint + frontend hook is a follow-up.
    # See docs/superpowers/plans/2026-05-19-rob-269-phase-4-ui-and-scheduler.md §4.
    ACTION_REPORT_BUNDLE_UI_ENABLED: bool = False
    # ROB-273 — gates the snapshot-backed advisory report generator surface
    # (MCP tool + HTTP POST endpoint). The generator can still be constructed
    # and called directly from tests / scripts; this flag only controls the
    # user-facing entrypoints. Decoupled from
    # ``ACTION_REPORT_BUNDLE_BASED_GENERATION_ENABLED`` because that flag
    # gates pre-DB rejection of *any* report carrying snapshot metadata —
    # turning on the generator surface independently lets us validate the
    # automated path against draft reports before activating the
    # stale-gate enforcement for the legacy create path.
    SNAPSHOT_BACKED_REPORT_GENERATOR_ENABLED: bool = False
    # ORDER PROPOSALS (ROB-816) — default-off SOT ledger + read/create MCP tools.
    # Gates MCP tool registration; the Telegram approval surface has its own gate (PR 2).
    ORDER_PROPOSALS_ENABLED: bool = False
    # ROB-871 — master gate for resting-class automatic submission. Telegram
    # approvals remain the fallback whenever this is off or eligibility fails.
    ORDER_PROPOSALS_AUTO_APPROVE: bool = False
    MANDATE_PLAN_PROPOSAL_ACCOUNT_MODES: str = ""
    # hk 3795 §3.5 (T3a): Telegram user ids allowed to answer a mandate card
    # (comma-separated, canonical decimal). Empty (default) = nobody can approve.
    MANDATE_APPROVER_TELEGRAM_USER_IDS: str = ""
    # AUTO-APPROVE-EXPAND (§40차) — selects which eligibility classification
    # `evaluate_auto_approve_eligibility` applies. Subordinate to
    # ORDER_PROPOSALS_AUTO_APPROVE: with that master gate off, nothing here runs.
    #   "off"      (default) ROB-871 resting-class rules, unchanged.
    #   "expanded" §40차: buys and *proven* profit-take sells drop the
    #              min_distance_pct floor (they must still be non-marketable so
    #              the veto button has an order left to cancel). Loss cuts, sells
    #              whose fee-netted expected P&L is <= 0, the ±1% break-even band,
    #              tagged proposals and anything unclassifiable stay
    #              approval-required.
    # Turning this to "expanded" is an operator decision; this repo ships "off".
    ORDER_PROPOSALS_AUTO_APPROVE_MODE: Literal["off", "expanded"] = "off"
    # TOSS-AUTO-FULL (§51) — a separate, default-off expansion for the live
    # Toss account.  It remains subordinate to ORDER_PROPOSALS_AUTO_APPROVE
    # and requires the post-submit veto path to obtain both a broker-terminal
    # cancellation snapshot and a Toss-ledger reconciliation result.  Keeping
    # this false in code means a deployment cannot make Toss auto-submittable
    # merely by enabling the pre-existing master/mode settings.
    ORDER_PROPOSALS_TOSS_LIVE_VETO_ENABLED: bool = False
    # ROB-1286 (§93차 A안) — watch-fire triggered repricing tick. Default off.
    # Arming this makes a KR intraday job spawn re-judgement sessions that end
    # at order_proposal_create, so it raises how many proposals reach the
    # approval machinery (including the §40/51차 auto-approve lane). It also
    # needs a claim store that is durable across *processes* (Prefect flow runs
    # are separate processes); the repo ships only a process-local one, so this
    # must stay false until that lands. run_gated_tick enforces that in code --
    # a non-dry spawner against a volatile store returns status="blocked".
    WATCH_TRIGGER_REPRICING_ENABLED: bool = False
    # hk 6145 — 세션 분봉 수집기(scripts/collect_session_minutes.py)의 고정 수집 목록.
    # 쉼표 구분, 기본 비어 있음. 매매 판단 정책(YAML)이 아니라 수집 설정이다.
    # 벤치마크 기본값(hk 6299 Q1). 고정 수집 목록은 보유 종목과 함께 고정 단계(예산 밖, 절대 자르지 않음).
    SESSION_MINUTES_FIXED_SYMBOLS_KR: str = "069500,229200"
    SESSION_MINUTES_FIXED_SYMBOLS_US: str = "SPY,QQQ,SMH"
    # 스크리너 스냅샷(DB-only) 프리셋별 상위 N 과 시장별 수집 종목 총 상한.
    SESSION_MINUTES_SCREENER_TOP_N: int = 20
    SESSION_MINUTES_MAX_SYMBOLS_KR: int = 150
    SESSION_MINUTES_MAX_SYMBOLS_US: int = 150
    # 단계별 예산(hk 6299). 고정(보유+고정 목록, 절대 자르지 않음), KR 장중 승격,
    # 장전 스크리너 상위 N, 나머지는 pick log. 쓰지 않은 예산은 다음 단계로 넘어간다.
    SESSION_MINUTES_BUDGET_FIXED: int = 50
    SESSION_MINUTES_BUDGET_INTRADAY: int = 40
    SESSION_MINUTES_BUDGET_SCREENER: int = 60
    SESSION_MINUTES_SCORING_TOP_N: int = 30
    SESSION_MINUTES_BUDGET_SCORING: int = 60
    SESSION_MINUTES_BUDGET_ON_DEMAND: int = Field(default=5, ge=0, le=20)
    SESSION_MINUTES_BUDGET_LEVEL_PLANS: int = Field(default=20, ge=0)
    # hk 6554 — US 장중 승격 순서: 거래대금(USD) 하한 이상이 먼저 온다(제외가 아니라 버킷).
    # 기본값은 임시 값이며 11-25 실측 dry-run 으로 다시 확인한다.
    SESSION_MINUTES_US_MOVER_MIN_DOLLAR_VOLUME: int = 100000
    # hk 6343 — research 분봉 HTTP ingest(Go 수집기 → auto_trader)와 수집 대상
    # 읽기 엔드포인트. 기본 off 이며 정확히 "true" 일 때만 열린다. 게이트가 꺼져
    # 있으면 어떤 경로든 DB 접근 전에 404 다. 토큰이 비어 있으면 403, 틀리면 401
    # 이며 세션 쿠키로 대체할 수 없다. 값은 로그·응답에 남기지 않는다.
    COLLECTION_STATUS_ENABLED: bool = False
    COLLECTION_STATUS_TOKEN: str = ""

    RESEARCH_MINUTES_INGEST_ENABLED: bool = False
    RESEARCH_MINUTES_INGEST_TOKEN: str = ""
    RESEARCH_MINUTES_INGEST_TOKEN_HEADER: str = "X-Research-Minutes-Ingest-Token"

    # hk 7464 — level-plan read API for fillwire. Default off; the surface
    # answers 404 before any DB access when the gate is not exactly "true", 403
    # when the token is unset and 401 when it is wrong. A session cookie is
    # never a substitute. ``LEVEL_PLANS_TOP_N`` is the per-market candidate cap
    # the producer uses (1..200).
    LEVEL_PLANS_ENABLED: bool = False
    LEVEL_PLANS_TOKEN: str = ""
    LEVEL_PLANS_TOKEN_HEADER: str = "X-Level-Plans-Token"
    LEVEL_PLANS_TOP_N: int = 20

    STRATEGY_REGISTRY_READ_ENABLED: bool = False
    STRATEGY_REGISTRY_READ_TOKEN: str = ""

    # hk 8221 — operator approve/pause from the board. Default off; a missing
    # gate, token or allowlist refuses with 403 before any database access.
    # The allowlist is a comma-separated list of exact emails.
    STRATEGY_APPROVAL_ENABLED: bool = False
    STRATEGY_APPROVAL_TOKEN: str = ""
    STRATEGY_APPROVAL_OPERATOR_EMAILS: str = ""

    # hk 8469 — board approval channel for order proposals. Default off; the
    # router gate refuses before any database access. The token must differ
    # from every other ``*_TOKEN`` setting. ``board`` proposals publish their
    # approval binding without a Telegram message.
    ORDER_APPROVAL_BOARD_ENABLED: bool = False
    ORDER_APPROVAL_BOARD_TOKEN: str = ""
    ORDER_APPROVAL_OPERATOR_EMAILS: str = ""
    ORDER_PROPOSALS_DEFAULT_APPROVAL_CHANNEL: Literal["telegram", "board"] = "telegram"

    # hk 8471 — order requests built from level plans (preview and create).
    # Default off; the gate refuses before any database access and then applies
    # the same board token and operator email rule as hk 8469.
    ORDER_REQUESTS_ENABLED: bool = False

    # hk 8543 — the board order draft box. Default off: the three MCP tools are
    # not registered and the read API answers 404 before any database access
    # unless this is exactly "true". The read API then applies the same board
    # token and operator email rule as hk 8469. Saving a draft has no side
    # effect (no order, proposal, reservation, E1 intent or ledger row).
    ORDER_DRAFTS_ENABLED: bool = False

    # hk 8701 — the existing Binance Spot Demo gate, mirrored here ONLY so the
    # DEFAULT MCP profile can register the binance_demo_* order tools when (and
    # only when) it is exactly "true". It is the same env var the execution
    # client and the smoke CLI already read; this adds no new flag and relaxes
    # nothing — every call still goes through the client's own fail-closed
    # construction (credentials, host allowlist, per-call confirm).
    BINANCE_SPOT_DEMO_ENABLED: bool = False
    BINANCE_LIVE_ACCOUNT_READ_ENABLED: bool = False

    # TradingView webhook ingest uses an in-body token because TradingView
    # alert webhooks cannot configure arbitrary authentication headers.
    TRADINGVIEW_ALERT_INGEST_ENABLED: str = "false"
    TRADINGVIEW_ALERT_INGEST_TOKEN: str = ""

    BENZINGA_PRO_INGEST_ENABLED: bool = False
    BENZINGA_PRO_INGEST_TOKEN: str = ""
    BENZINGA_PRO_INGEST_TOKEN_HEADER: str = "X-Benzinga-Pro-Ingest-Token"
    SESSION_MINUTES_BENZINGA_PRO_MOVERS_ENABLED: bool = False

    # hk 7491 — chart readers (get_ohlcv canonical read, retro get_bars) ask the
    # fillwire chart API first and fall back to the DB on any error or timeout.
    # Default off; exactly "true" opens it. The base URL and bearer token are
    # operator-set and never logged or echoed.
    FILLWIRE_CHART_API_ENABLED: bool = False
    FILLWIRE_CHART_API_BASE_URL: str = ""
    FILLWIRE_CHART_API_TOKEN: str = ""
    FILLWIRE_CHART_API_TIMEOUT_SECONDS: Annotated[float, Field(gt=0, le=10)] = 2.0

    @field_validator(
        "RESEARCH_MINUTES_INGEST_ENABLED",
        "COLLECTION_STATUS_ENABLED",
        "STRATEGY_REGISTRY_READ_ENABLED",
        "STRATEGY_APPROVAL_ENABLED",
        "ORDER_APPROVAL_BOARD_ENABLED",
        "ORDER_REQUESTS_ENABLED",
        "ORDER_DRAFTS_ENABLED",
        "BINANCE_SPOT_DEMO_ENABLED",
        "BINANCE_LIVE_ACCOUNT_READ_ENABLED",
        "BENZINGA_PRO_INGEST_ENABLED",
        "SESSION_MINUTES_BENZINGA_PRO_MOVERS_ENABLED",
        "LEVEL_PLANS_ENABLED",
        "FILLWIRE_CHART_API_ENABLED",
        mode="before",
    )
    @classmethod
    def _exact_true_ingest_gate(cls, value: object) -> bool:
        """Only exactly ``"true"`` (or a real bool) opens the gate.

        pydantic's bool coercion accepts ``1`` / ``yes`` / ``on`` / ``TRUE``;
        the contract says the surface opens only on exactly ``"true"``.
        """
        if isinstance(value, bool):
            return value
        return isinstance(value, str) and value == "true"

    # ROB-816 PR 2 — Telegram approval flow (default off)
    ORDER_PROPOSALS_TELEGRAM_ENABLED: bool = False
    ORDER_PROPOSALS_TELEGRAM_BOT_TOKEN: str = ""
    ORDER_PROPOSALS_TELEGRAM_TOKEN: str = ""
    ORDER_PROPOSALS_TELEGRAM_TOKEN_HEADER: str = "X-Telegram-Bot-Api-Secret-Token"
    ORDER_PROPOSALS_TELEGRAM_CHAT_ALLOWLIST_STR: str = ""
    # ROB-1052 — optional second destination for auto-approve/fill/expiry
    # notices so human approval cards stay visible.  Empty chat id + no
    # thread id reproduces the pre-split behavior exactly: every notice is
    # delivered exactly where it went before (auto-approve and expiry to
    # ``allowlist[0]``, fills to every ``TELEGRAM_CHAT_IDS_STR`` chat).
    # A thread id alone keeps one chat and splits by forum topic; a chat id
    # sends notices to a separate chat (add it to the allowlist so auto-veto
    # callbacks from that chat stay authorized).
    ORDER_PROPOSALS_TELEGRAM_NOTICES_CHAT_ID: str = ""
    # Raw string so an empty env value cannot fail startup validation; parsed
    # (and validated) lazily in `order_proposals_telegram_notices_destination`.
    ORDER_PROPOSALS_TELEGRAM_NOTICES_THREAD_ID: str = ""
    # Keep the current callback buttons by default.  Operators may retire
    # Telegram mutation buttons only after the authenticated /invest route has
    # been deployed and verified; the URL entrypoint remains separate.
    TELEGRAM_INLINE_APPROVAL_ENABLED: bool = True
    ORDER_PROPOSALS_SUBMIT_AGENT_ID: str = ""
    # W5 — durable Telegram callback inbox. Three INDEPENDENT default-off
    # gates, armed in a fixed order (worker -> recovery schedule + process
    # restart -> durable ingress); see
    # docs/runbooks/telegram-callback-durable-inbox.md.
    #
    # Turning DURABLE on moves the webhook from "run the whole approval
    # workflow inline" to "commit a normalized envelope and ACK". That is only
    # safe if something is actually draining the inbox, so the ingress itself
    # refuses traffic (sanitized 503) unless the worker and recovery gates are
    # BOTH on -- a config-level guard, not a documentation-level one.
    ORDER_PROPOSALS_TELEGRAM_CALLBACK_DURABLE_ENABLED: bool = False
    # Arms the per-job TaskIQ worker. With this off the task returns
    # {"status": "disabled", "job_id": "<canonical UUID>"} before touching
    # PostgreSQL at all.
    ORDER_PROPOSALS_TELEGRAM_CALLBACK_WORKER_ENABLED: bool = False
    # Arms the recovery sweep's cron label AND its execution. Recovery runs
    # handlers, so it is subordinate to the worker gate as well.
    ORDER_PROPOSALS_TELEGRAM_CALLBACK_RECOVERY_SCHEDULE_ENABLED: bool = False
    # Read at import time by the schedule label; changing it needs a restart.
    ORDER_PROPOSALS_TELEGRAM_CALLBACK_RECOVERY_CRON: str = "* * * * *"
    # The Redis kick is best-effort: the committed row is the durable ACK, so
    # a slow or dead broker must never hold the webhook thread open. Keep a
    # finite, positive, bounded domain: inf/nan would turn the ACK into an
    # unbounded wait, and zero/negative values are not a meaningful deadline.
    ORDER_PROPOSALS_TELEGRAM_CALLBACK_ENQUEUE_TIMEOUT_SECONDS: Annotated[
        float, Field(gt=0.0, le=10.0, allow_inf_nan=False)
    ] = 2.0
    # Web approval surfaces are default-disabled until a post-deploy operator
    # explicitly enables them. Loss-cut confirmation retains its own gate.
    INVEST_APPROVALS_ENABLED: bool = False
    INVEST_LOSS_CUT_EVIDENCE_ENABLED: bool = False
    INVEST_LOSS_CUT_APPROVAL_ENABLED: bool = False

    # ROB-897: gate for the scheduleless order_proposal valid_until expiry sweep
    # TaskIQ task. Default off -- the sweep runs manually first (dry_run MCP tool
    # `order_proposal_expire_sweep`); recurrence is a separate decision after
    # manual reps, mirroring `toss_manual_activity_sweep_enabled` (ROB-866).
    order_proposal_expire_sweep_enabled: bool = False
    # #1112: the 16:30 / 07:00 KST night sweep (stale `proposed` groups past
    # valid_until -> expired, and KIS leftover resting DAY buy rungs ->
    # expired[inference]). Records only; never reaches a broker. BOTH default
    # off: `_enabled` gates the task body, `_schedule_enabled` gates whether the
    # declared cron labels are attached at import (scheduler restart needed).
    # Activation is the desk's decision, not this repo's.
    order_proposal_night_sweep_enabled: bool = False
    order_proposal_night_sweep_schedule_enabled: bool = False
    # ROB-1460: mechanical loss-cut. All default off. Plan writes need the
    # migration applied first. Shadow only records and never reaches a broker.
    # Live needs the switch AND the market AND the account mode, plus each
    # market's thresholds_confirmed in the trading policy.
    LOT_EXIT_PLAN_WRITE_ENABLED: bool = False
    MECHANICAL_LOSS_CUT_SHADOW_ENABLED: bool = False
    MECHANICAL_LOSS_CUT_LIVE_ENABLED: bool = False
    MECHANICAL_LOSS_CUT_LIVE_MARKETS: str = ""
    MECHANICAL_LOSS_CUT_LIVE_ACCOUNT_MODES: str = ""

    @property
    def mandate_approver_telegram_user_ids(self) -> frozenset[int]:
        """The closed principal list of the mandate callbacks (§3.5).

        Fail-closed: an empty value, or a value with any entry that is not a
        canonical positive decimal within Telegram's bound, is the empty set.
        """
        raw = self.MANDATE_APPROVER_TELEGRAM_USER_IDS.strip()
        if not raw:
            return frozenset()
        ids: set[int] = set()
        for token in raw.split(","):
            token = token.strip()
            if not re.fullmatch(r"[1-9][0-9]{0,15}", token) or int(token) > 2**52 - 1:
                return frozenset()
            ids.add(int(token))
        return frozenset(ids)

    @property
    def order_proposals_telegram_chat_allowlist(self) -> list[str]:
        return [
            chat_id.strip()
            for chat_id in self.ORDER_PROPOSALS_TELEGRAM_CHAT_ALLOWLIST_STR.split(",")
            if chat_id.strip()
        ]

    @property
    def order_proposals_telegram_notices_destination(
        self,
    ) -> OrderProposalsNoticesDestination:
        """Resolve the auto-approve/fill/expiry notice destination.

        ``configured`` reports whether any ``ORDER_PROPOSALS_TELEGRAM_NOTICES_*``
        value was supplied at all; callers use it to decide between the new
        single-destination routing and today's per-class default fan-out.
        ``chat_id`` falls back to the approval allowlist's first entry so a
        thread-only configuration still resolves a concrete chat.
        """
        notices_chat = self.ORDER_PROPOSALS_TELEGRAM_NOTICES_CHAT_ID.strip()
        allowlist = self.order_proposals_telegram_chat_allowlist
        raw_thread = self.ORDER_PROPOSALS_TELEGRAM_NOTICES_THREAD_ID.strip()
        thread_id: int | None = None
        thread_configured = False
        if raw_thread:
            try:
                parsed_thread = int(raw_thread)
            except ValueError:
                parsed_thread = None
            # Telegram forum topic ids are positive ints; anything else
            # (malformed, zero, negative) counts as "not configured" so the
            # pre-split fallback stays exact.
            if parsed_thread is not None and parsed_thread > 0:
                thread_id = parsed_thread
                thread_configured = True
        return OrderProposalsNoticesDestination(
            chat_id=notices_chat or (allowlist[0] if allowlist else None),
            message_thread_id=thread_id,
            configured=bool(notices_chat) or thread_configured,
        )

    # ROB-214 — recurring reconciliation scheduler remains disabled unless explicitly enabled.
    execution_ledger_reconcile_scheduler_enabled: bool = False
    execution_ledger_reconcile_scheduler_cron: str = "*/30 * * * *"
    execution_ledger_reconcile_scheduler_window_hours: int = 24

    trader_agent_id: str = "6b2192cc-14fa-4335-b572-2fe1e0cb54a7"

    # Task 889 — /trader read-only operator page. The open-orders snapshot TTL
    # is deliberately short (AC: 30-60 s); a committed fill also busts it
    # immediately through the execution-ledger post-upsert downstream hook.
    trader_open_orders_cache_ttl_seconds: Annotated[int, Field(ge=30, le=60)] = 45

    public_base_url: str = "https://mgh3326.duckdns.org"
    # Explicit public host for approval deep links.  Unlike the historic
    # public_base_url, this has no default: an absent value omits the button
    # rather than sending an operator to an assumed deployment host.
    INVEST_PUBLIC_BASE_URL: str = ""

    # Alpaca paper-trading broker adapter (ROB-57)
    # Only paper credentials/endpoint — no live trading support.
    alpaca_paper_api_key: str | None = None
    alpaca_paper_api_secret: SecretStr | None = None
    alpaca_paper_expected_account_id_suffix: str | None = None
    alpaca_paper_expected_account_number_suffix: str | None = None
    # directional-lab uses a distinct Alpaca paper account. The endpoint is
    # intentionally shared; credentials are not allowed to fall back.
    alpaca_paper_lab_api_key: str | None = None
    alpaca_paper_lab_api_secret: SecretStr | None = None
    alpaca_paper_lab_expected_account_id_suffix: str | None = None
    alpaca_paper_lab_expected_account_number_suffix: str | None = None
    # Clean-account onboarding. Credentials are intentionally a separate
    # namespace; they must never fall back to default or lab credentials.
    alpaca_paper_crypto_enabled: bool = False
    alpaca_paper_crypto_api_key: str | None = None
    alpaca_paper_crypto_api_secret: SecretStr | None = None
    # Expected suffixes are deployment bindings, not account-purpose labels.
    # They are required for the clean onboarding profile and are never inferred
    # from the credential keyset or from an MCP/profile name.
    alpaca_paper_crypto_expected_account_id_suffix: str | None = None
    alpaca_paper_crypto_expected_account_number_suffix: str | None = None
    alpaca_paper_base_url: str = "https://paper-api.alpaca.markets"
    alpaca_paper_data_base_url: str = "https://data.alpaca.markets"

    # ROB-326 — US dual-paper premarket preview/preflight path (read-only, default off)
    us_dual_paper_preview_enabled: bool = False

    # ROB-842 — automated Alpaca paper submit boundary (preview→claim→POST). The
    # automated cohort broker mutation is fail-closed unless this gate is armed.
    alpaca_paper_automated_submit_enabled: bool = False
    # ROB-1474: scheduleless US paper list strategy; both switches are required.
    mock_strategy_us_enabled: bool = False
    orb_paper_runner_enabled: str = "false"

    @field_validator("alpaca_paper_base_url", mode="before")
    @classmethod
    def validate_alpaca_paper_base_url(cls, v: Any) -> str:
        _PAPER_URL = "https://paper-api.alpaca.markets"
        _FORBIDDEN = {"https://api.alpaca.markets", "https://data.alpaca.markets"}
        normalised = str(v).rstrip("/")
        if normalised in _FORBIDDEN:
            raise ValueError(
                f"alpaca_paper_base_url must be the paper endpoint "
                f"({_PAPER_URL}), got '{normalised}' which is a forbidden URL"
            )
        if normalised != _PAPER_URL:
            raise ValueError(
                f"alpaca_paper_base_url must be exactly '{_PAPER_URL}', "
                f"got '{normalised}'"
            )
        return normalised

    @field_validator("SECRET_KEY")
    @classmethod
    def validate_secret_key(cls, v: str) -> str:
        """SECRET_KEY 보안 검증"""
        if len(v) < 32:
            raise ValueError(
                "SECRET_KEY는 최소 32자 이상이어야 합니다. "
                "openssl rand -hex 32 명령으로 생성하세요."
            )
        has_upper = any(c.isupper() for c in v)
        has_lower = any(c.islower() for c in v)
        has_digit = any(c.isdigit() for c in v)
        if not (has_upper and has_lower and has_digit):
            raise ValueError(
                "SECRET_KEY must contain uppercase, lowercase, and digits for security"
            )
        # 약한 기본값 차단
        weak_keys = [
            "your_secret_key_here",
            "changeme",
            "secret",
            "your_secret_key_here_use_openssl_rand_hex_32",
            "test",
            "password",
            "12345",
        ]
        if v.lower() in weak_keys:
            raise ValueError(
                f"보안 경고: '{v}'는 약한 SECRET_KEY입니다. "
                "프로덕션에서는 강력한 랜덤 키를 사용하세요. "
                "생성 방법: openssl rand -hex 32"
            )
        unique_chars = set(v)
        unique_ratio = len(unique_chars) / len(v)
        # 허용 가능한 강도: openssl rand -hex 32 결과(64자, ~0.25 고유도)도 통과해야 함
        if len(unique_chars) < 10 or unique_ratio < 0.2:
            raise ValueError(
                "SECRET_KEY의 엔트로피가 너무 낮습니다. "
                "openssl rand -hex 32 등으로 생성한 충분히 랜덤한 값을 사용하세요."
            )
        return v

    @field_validator("PUBLIC_API_PATHS", mode="before")
    @classmethod
    def validate_public_api_paths(cls, v: list[str] | str) -> list[str]:
        """Ensure PUBLIC_API_PATHS is parsed consistently from env strings."""
        if isinstance(v, str):
            value = v.strip()
            if not value:
                return []
            if value.startswith("["):
                parsed = json.loads(value)
                if not isinstance(parsed, list) or not all(
                    isinstance(path, str) for path in parsed
                ):
                    raise ValueError(
                        "PUBLIC_API_PATHS JSON value must be a string list"
                    )
                return [path.strip() for path in parsed if path.strip()]
            return [path.strip() for path in value.split(",") if path.strip()]
        return v or []

    @field_validator("INVESTMENT_ADVISORY_DRAFT_PROFILES", mode="before")
    @classmethod
    def _parse_advisory_draft_profiles(cls, v: list[str] | str) -> list[str]:
        """Parse comma-separated or JSON-list env into a clean profile list.

        Mirrors ``validate_public_api_paths`` so operators can set
        ``INVESTMENT_ADVISORY_DRAFT_PROFILES=A_ADVISOR,B_ADVISOR`` (or a JSON
        list) in env. ``NoDecode`` on the field keeps pydantic-settings from
        JSON-decoding the raw string before this runs.
        """
        if isinstance(v, str):
            value = v.strip()
            if not value:
                return []
            if value.startswith("["):
                parsed = json.loads(value)
                if not isinstance(parsed, list) or not all(
                    isinstance(p, str) for p in parsed
                ):
                    raise ValueError(
                        "INVESTMENT_ADVISORY_DRAFT_PROFILES JSON value must be a "
                        "string list"
                    )
                return [p.strip() for p in parsed if p.strip()]
            return [p.strip() for p in value.split(",") if p.strip()]
        return v or []

    @field_validator("LOSS_CUT_ALLOWED_AGENT_IDS", mode="before")
    @classmethod
    def _parse_loss_cut_allowlist(cls, v: list[str] | str) -> list[str]:
        """Parse comma-separated or JSON-list env into a clean agent-id list.

        ROB-800 — allowlist of MCP caller agent ids permitted to place a
        sanctioned loss_cut. Defaults to the single Trader agent (backcompat).
        """
        if isinstance(v, list):
            return [str(p).strip() for p in v if str(p).strip()]
        value = (v or "").strip()
        if not value:
            return []
        if value.startswith("["):
            try:
                parsed = json.loads(value)
            except ValueError:
                parsed = []
            if isinstance(parsed, list):
                return [str(p).strip() for p in parsed if str(p).strip()]
        return [p.strip() for p in value.split(",") if p.strip()]

    @property
    def loss_cut_allowed_agent_ids(self) -> list[str]:
        return self.LOSS_CUT_ALLOWED_AGENT_IDS

    @field_validator("SENTRY_TRACES_SAMPLE_RATE", "SENTRY_PROFILES_SAMPLE_RATE")
    @classmethod
    def validate_sentry_sample_rate(cls, value: float) -> float:
        """Ensure Sentry sample rate is between 0.0 and 1.0."""
        if not 0.0 <= value <= 1.0:
            raise ValueError("Sentry sample rates must be between 0.0 and 1.0")
        return value

    # Environment setting for cookie security
    ENVIRONMENT: str = "development"  # development, production

    # Logging
    LOG_LEVEL: str = "INFO"  # DEBUG, INFO, WARNING, ERROR, CRITICAL

    # API Documentation
    DOCS_ENABLED: bool = True  # 개발 환경: True, 프로덕션: False

    # TradingAgents advisory runner (ROB-9)
    tradingagents_repo_path: str | None = None
    tradingagents_python: str | None = None
    tradingagents_runner_path: str | None = None
    tradingagents_base_url: str = "http://127.0.0.1:8796/v1"
    tradingagents_model: str = "gpt-5.5"
    tradingagents_default_analysts: str = "market"
    tradingagents_subprocess_timeout_sec: int = 300
    tradingagents_max_debate_rounds: int = 1
    tradingagents_max_risk_discuss_rounds: int = 1
    tradingagents_max_recur_limit: int = 30
    tradingagents_output_language: str = "English"
    tradingagents_checkpoint_enabled: bool = False
    tradingagents_memory_log_path: str | None = None

    # Research Pipeline (ROB-112)
    RESEARCH_PIPELINE_ENABLED: bool = False
    RESEARCH_PIPELINE_ANALYZE_STOCK_ENABLED: bool = False
    RESEARCH_PIPELINE_DUAL_WRITE_ENABLED: bool = False

    # Prospective screener pick log (screener bakeoff §140, PR #1940).
    # Default-off observation of discover_buy_candidates_fanout returns.
    # Fail-open. No scheduler. Operator enables after alembic upgrade head.
    SCREENER_PICK_LOG_ENABLED: bool = False

    # get_top_stocks(market="us") quality floors (#922 / strategy-lab retro U-3).
    # Raw USD. Unlike the opt-in KR floors these are defaults because the
    # unfiltered US movers lists are dominated by sub-floor small caps and
    # leveraged/inverse ETFs. Rows missing market_cap/turnover evidence fail
    # closed (excluded and counted); include_illiquid=true bypasses the whole
    # default bar, and explicit tool args override these defaults.
    us_top_stocks_min_market_cap: float = 2_000_000_000
    us_top_stocks_min_turnover: float = 1_000_000

    BITHUMB_API_KEY: SecretStr | None = None
    BITHUMB_API_SECRET: SecretStr | None = None
    BITHUMB_LIVE_PILOT_ENABLED: str = "false"

    # Naver Remote-Debug Audit (ROB-323)
    remote_debug_audit_enabled: bool = False

    model_config = SettingsConfigDict(
        env_file=os.getenv("ENV_FILE", ".env"),
        env_file_encoding="utf-8",
        case_sensitive=False,  # 대소문자 구분 안 함
        env_parse_none_str="None",  # None 문자열 파싱
        # JSON 자동 파싱 비활성화
        env_parse_enums=True,
        extra="ignore",  # 추가 필드 무시
    )


settings = _load_settings()  # import 하면 전역 singleton


def _has_nonempty_value(value: Any) -> bool:
    return bool(str(value or "").strip())


def validate_kis_mock_config(settings_obj: Any = settings) -> list[str]:
    """Return missing KIS mock env names without exposing configured values."""

    missing: list[str] = []
    if not bool(getattr(settings_obj, "kis_mock_enabled", False)):
        missing.append("KIS_MOCK_ENABLED")
    if not _has_nonempty_value(getattr(settings_obj, "kis_mock_app_key", None)):
        missing.append("KIS_MOCK_APP_KEY")
    if not _has_nonempty_value(getattr(settings_obj, "kis_mock_app_secret", None)):
        missing.append("KIS_MOCK_APP_SECRET")
    if not _has_nonempty_value(getattr(settings_obj, "kis_mock_account_no", None)):
        missing.append("KIS_MOCK_ACCOUNT_NO")
    return missing


def validate_kiwoom_mock_config(settings_obj: Any = settings) -> list[str]:
    """Return missing Kiwoom mock env names without exposing configured values."""

    missing: list[str] = []
    if not bool(getattr(settings_obj, "kiwoom_mock_enabled", False)):
        missing.append("KIWOOM_MOCK_ENABLED")
    if not _has_nonempty_value(getattr(settings_obj, "kiwoom_mock_app_key", None)):
        missing.append("KIWOOM_MOCK_APP_KEY")
    if not _has_nonempty_value(getattr(settings_obj, "kiwoom_mock_app_secret", None)):
        missing.append("KIWOOM_MOCK_APP_SECRET")
    if not _has_nonempty_value(getattr(settings_obj, "kiwoom_mock_account_no", None)):
        missing.append("KIWOOM_MOCK_ACCOUNT_NO")
    return missing


def validate_kiwoom_live_marketdata_config(settings_obj: Any = settings) -> list[str]:
    """Return missing Kiwoom live read-only env names without exposing values.

    Read-only chart access only. Deliberately does NOT check an account number:
    the live read-only client has no account surface at all.
    """

    missing: list[str] = []
    if not bool(getattr(settings_obj, "kiwoom_live_marketdata_enabled", False)):
        missing.append("KIWOOM_LIVE_MARKETDATA_ENABLED")
    if not _has_nonempty_value(getattr(settings_obj, "kiwoom_live_app_key", None)):
        missing.append("KIWOOM_LIVE_APP_KEY")
    if not _has_nonempty_value(getattr(settings_obj, "kiwoom_live_app_secret", None)):
        missing.append("KIWOOM_LIVE_APP_SECRET")
    return missing


def validate_kiwoom_mock_us_config(settings_obj: Any = settings) -> list[str]:
    """Return missing Kiwoom mock US env names without exposing configured values.

    ROB-867: US namespace is completely independent from KR. It never reads or
    falls back to ``kiwoom_mock_*`` credentials.
    """

    missing: list[str] = []
    if not bool(getattr(settings_obj, "kiwoom_mock_us_enabled", False)):
        missing.append("KIWOOM_MOCK_US_ENABLED")
    if not _has_nonempty_value(getattr(settings_obj, "kiwoom_mock_us_app_key", None)):
        missing.append("KIWOOM_MOCK_US_APP_KEY")
    if not _has_nonempty_value(
        getattr(settings_obj, "kiwoom_mock_us_app_secret", None)
    ):
        missing.append("KIWOOM_MOCK_US_APP_SECRET")
    if not _has_nonempty_value(
        getattr(settings_obj, "kiwoom_mock_us_account_no", None)
    ):
        missing.append("KIWOOM_MOCK_US_ACCOUNT_NO")
    return missing


def validate_toss_api_config(settings_obj: Any = settings) -> list[str]:
    """Return missing Toss Open API env names without exposing configured values."""

    missing: list[str] = []
    if not bool(getattr(settings_obj, "toss_api_enabled", False)):
        missing.append("TOSS_API_ENABLED")
    mode = getattr(settings_obj, "broker_token_issuance_mode", "self")
    if mode in {"gatewayd", "cache_only"}:
        has_client_id = _has_nonempty_value(
            getattr(settings_obj, "toss_api_client_id", None)
        )
        has_namespace_fp = _has_nonempty_value(
            getattr(settings_obj, "toss_token_namespace_fp", None)
        )
        if not (has_client_id or has_namespace_fp):
            missing.append("TOSS_TOKEN_NAMESPACE_FP or TOSS_API_CLIENT_ID")
        return missing
    if not _has_nonempty_value(getattr(settings_obj, "toss_api_client_id", None)):
        missing.append("TOSS_API_CLIENT_ID")
    if not _has_nonempty_value(getattr(settings_obj, "toss_api_client_secret", None)):
        missing.append("TOSS_API_CLIENT_SECRET")
    return missing


def validate_remote_debug_audit_config(settings_obj: Any = settings) -> list[str]:
    """Return missing env names for the remote-debug audit CLI (names only).

    Default-disabled: only ``REMOTE_DEBUG_AUDIT_ENABLED=true`` is required. The
    Chrome endpoint is fixed (127.0.0.1:9222) and carries no secret, so nothing
    else is gated here.
    """
    missing: list[str] = []
    if not bool(getattr(settings_obj, "remote_debug_audit_enabled", False)):
        missing.append("REMOTE_DEBUG_AUDIT_ENABLED")
    return missing
