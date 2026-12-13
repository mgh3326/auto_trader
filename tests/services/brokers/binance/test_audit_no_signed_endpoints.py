"""Locks invariants for ROB-285:

1. The Binance public-adapter package lives at exactly one path:
   app/services/brokers/binance/.
2. The package source contains no signed-endpoint surface (no method names
   matching the Binance signed-endpoint vocabulary, no X-MBX-APIKEY header
   constants).

Pre-existing string references to "binance" (e.g., fundamentals/news/research
handlers that mention Binance as a venue name) are recorded in
``ALLOWED_LEGACY_FILES`` and tracked explicitly. New code that references
Binance at the HTTP-client level must live inside the public-adapter package.

If this test starts failing, a future PR either added a parallel Binance
location or introduced signed-endpoint code. Extend the ALLOWED set with
explicit justification in the PR description, or roll back the change.
"""

from __future__ import annotations

import ast
import pathlib
import re
import subprocess

# Allowed package directories for new Binance-related code in this PR.
# - app/services/brokers/binance: the public adapter (REST + WS) + the
#   spot_demo signed sub-package (ROB-296) + the demo ledger sub-package
#   (ROB-298). The legacy testnet sub-package was deleted in ROB-298.
# - app/services/instrument_health: write surface for crypto_instrument_health
#   (mentions Binance in docstrings as the first consumer; the service is
#   generic and could later be consumed by other crypto adapters).
ALLOWED_PACKAGE_PATHS: frozenset[str] = frozenset(
    {
        "app/services/brokers/binance",
        "app/services/instrument_health",
    }
)

# Pre-existing files (audit performed 2026-05-20 prior to ROB-285) that
# reference "binance" as a string/venue name only — no HTTP client behavior
# beyond the legacy fundamentals/news endpoints. New parallel Binance code
# must live inside ``ALLOWED_PACKAGE_PATHS`` and must not be added here.
ALLOWED_LEGACY_FILES: frozenset[str] = frozenset(
    {
        # hk 8940 — inbound Fillwire route mounting and machine-token gate.
        # Binance exchange clients and all fill ingest handling stay in the
        # Binance package. These files do not connect to Binance or sign calls.
        "app/main.py",
        "app/middleware/auth.py",
        # hk 8793 — the E1 gateway's ``binance_spot_demo`` account. These files
        # name Binance as an account/venue label and hold decisions, ids, store
        # reads and the closed child shapes. None defines an HTTP/WS client,
        # signing, credential or endpoint: the one send goes through hk 8701's
        # ``SpotDemoOrderService.submit_e1`` inside the Spot Demo package. That
        # service owns the durable claim, signed send and broker evidence.
        "app/models/execution_intent.py",
        "app/routers/execution_intent_gateway.py",
        "app/schemas/execution_intent.py",
        "app/services/execution_intent_gateway/binance_demo_decisions.py",
        "app/services/execution_intent_gateway/binance_demo_forwarder.py",
        "app/services/execution_intent_gateway/binance_demo_gateway.py",
        # Shared, pure identity and receipt vocabulary used by the ledger and E1.
        "app/core/binance_demo_ids.py",
        "app/core/binance_demo_lifecycle.py",
        "app/services/execution_intent_gateway/binance_demo_issuer.py",
        "app/services/execution_intent_gateway/binance_demo_reads.py",
        "app/services/execution_intent_gateway/binance_demo_resolver.py",
        "app/services/execution_intent_gateway/binance_demo_store.py",
        "app/services/execution_intent_gateway/decisions.py",  # closed refusal code only
        "app/services/execution_intent_gateway/gateway.py",
        "app/services/execution_intent_gateway/level_plan_issue_http.py",
        "app/services/execution_intent_gateway/store.py",
        # hk 7906 — the plan candidate module names "binance" only as the
        # scoring-market label it skips (USD-M scoring vs the spot plan). It
        # has no HTTP/WS client or signed endpoint; the level-plan package's
        # one broker import is the public daily-kline reader in producer.py.
        "app/services/level_plans/scoring.py",
        # hk 8793 — the writer uses Binance only as the market and advisory
        # lock key for publication. No transport or broker imports.
        "app/services/level_plans/store.py",
        # hk 8002 — the plan v2 venue/market vocabulary names ``BINANCE`` and
        # ``binance`` as closed labels (plan market, venue, demo account type).
        # Neither file has an HTTP/WS client, a signed endpoint or a broker import.
        "app/schemas/level_plans_v2.py",
        "app/services/level_plans/v2.py",
        # hk 7545 — market label for assigning UTC daily candle settlement
        # to its session date. The scorer uses its existing input readers.
        "app/services/candidate_scoring/early_detection.py",
        # hk 6729 — execution-stage metrics use "binance" only as a closed venue
        # label value; the module has no HTTP/WS client or signed endpoint.
        "app/monitoring/execution_metrics.py",
        # hk 8849 — the market-context read-through names Binance USD-M as the
        # provider of its funding/open-interest parts. It defines no endpoint, key,
        # signing or request shape: the public GET collectors stay in
        # ``app/services/external/crypto_insights.py``; this module only hands an
        # ``httpx`` client with a request counter to them and stores the result.
        "app/services/market_context/crypto.py",
        # hk 7454 — the strategy registry stores "binance" as a market label.
        # It has no HTTP/WS client or signed endpoint.
        "app/services/strategy_registry.py",
        # hk 7314 — the mock signal fan-out record uses "binance_spot_demo" /
        # "binance_futures_demo" only as route labels; it has no HTTP/WS client.
        "app/services/mock_signal_fanout.py",
        # ROB-849 — canonical cohort orchestration stores the exact venue/source
        # literals and consumes the one existing public REST client. None of
        # these files defines a parallel Binance HTTP/WS client or signed path.
        "app/jobs/paper_cohort.py",
        "app/models/paper_cohort.py",
        "app/services/paper_cohort/cohort_service.py",
        "app/services/paper_cohort/contracts.py",
        "app/services/paper_cohort/market_snapshot.py",
        "app/services/paper_cohort/native_links.py",
        "app/services/paper_cohort/provenance.py",
        "app/services/paper_cohort/runner.py",
        "app/services/paper_cohort/signals.py",
        "app/services/paper_cohort/venue_quotes.py",
        "app/mcp_server/tooling/fundamentals_handlers.py",
        "app/mcp_server/tooling/fundamentals_sources_binance.py",
        "app/mcp_server/tooling/fundamentals_sources_naver.py",
        "app/mcp_server/tooling/fundamentals/_crypto.py",
        # ROB-443: crypto screener snapshot funding-rate enrichment. No new Binance
        # HTTP code — it imports the existing public funding fetcher
        # (_fetch_funding_rate_batch in fundamentals_sources_binance, already
        # allow-listed); the Binance reference here is only that import path.
        "app/services/invest_crypto_screener_snapshots/derivatives.py",
        "app/models/research_backtest.py",
        "app/schemas/research_backtest.py",
        "app/services/crypto_insight_snapshots/builder.py",
        "app/services/crypto_news_relevance_service.py",
        "app/services/daily_candles/repository.py",
        "app/services/external/crypto_insights.py",
        "app/services/invest_crypto_naver_adapter/adapter.py",
        "app/services/invest_view_model/market_dashboard_service.py",
        "app/services/invest_view_model/market_parity_service.py",
        "app/services/market_events/taxonomy.py",
        "app/services/news_payload_normalizer.py",
        "app/services/news_radar_classifier.py",
        "app/services/research_backtest_parser.py",
        "app/utils/symbol_mapping.py",
        # ROB-285 additions outside the broker package — referenced because
        # the docstring or sentry tag mentions "Binance" as the first
        # consumer / source of these flows.
        "app/models/crypto_instrument_health.py",
        # ROB-298 — the Spot Demo order ledger ORM model lives under
        # app/models/. The model is registered in app/models/__init__.py
        # (one-line import); both files are tracked here so the audit
        # doesn't flag them as "unexpected Binance locations". The legacy
        # binance_testnet_order_ledger.py file was deleted in ROB-298.
        "app/models/binance_demo_order_ledger.py",
        # ROB-1474 — shared paper/demo attribution ORM: Binance appears only
        # in the closed venue literals and CHECK. No HTTP/WS client, signing,
        # credentials or endpoints; actual adapters remain in the one package.
        "app/models/mock_strategy.py",
        # ROB-1474 — frozen-list signal/sizing and manual paper/demo episode
        # orchestration. crypto_brokers composes the existing in-package Demo
        # clients; none of these files implements Binance HTTP/WS or signing.
        # Authority: hk:doc decision/2026-11-02/mock-trading-all-venues-no-caps;
        # default-off gates and exact Demo endpoint/identity checks remain.
        "app/services/mock_strategy/crypto_brokers.py",
        "app/services/mock_strategy/crypto_orders.py",
        "app/services/mock_strategy/crypto_runner.py",
        "app/services/mock_strategy/crypto_signals.py",
        # hk 5910 — recorder.py is the sole writer of review.mock_strategy_orders
        # and only names the "binance_spot_demo" venue for the -2013 absence
        # closure (decision/2026-11-21/at-binance-demo-not-found). Pure ledger
        # state transition; no HTTP/WS, signing, credential or endpoint behavior.
        "app/services/mock_strategy/recorder.py",
        # hk 7442 — the TradingView alert -> mock order bridge names the
        # "binance_spot_demo"/"binance_futures_demo" venue literals only; every
        # Binance call goes through the existing app/services/mock_strategy/
        # adapters above. No HTTP/WS, signing, credential or endpoint behavior.
        "app/services/tv_mock_bridge.py",
        # hk 8211 — the level-plan mock executor names the "binance_spot_demo"
        # venue and the "binance" plan market as closed labels; every Binance
        # call goes through the existing spot demo execution client and the
        # app/services/mock_strategy/ adapters (adapter.py wraps that client's
        # public methods and builds nothing itself). No HTTP/WS, signing,
        # credential or endpoint behavior of its own.
        "app/services/level_plan_mock_executor/__init__.py",
        "app/services/level_plan_mock_executor/adapter.py",
        "app/services/level_plan_mock_executor/constants.py",
        "app/services/level_plan_mock_executor/core.py",
        "app/services/level_plan_mock_executor/runner.py",
        # hk 4702 — the TREND-TSMOM-v1 durable-state ORM model (same precedent as
        # the retired H5 model, hk 6457): persistence only, review.binance_trend_* tables, no
        # HTTP/WS, signing, credential, or endpoint behavior.
        "app/models/binance_trend.py",
        # hk 7369 — the USD-M demo income-evidence ORM model (same precedent as
        # binance_trend.py above): persistence only, review.binance_usdm_income,
        # no HTTP/WS, signing, credential, or endpoint behavior.
        "app/models/binance_usdm_income.py",
        "app/models/__init__.py",
        # hk 3816 — retro/v1 mock_experiments read model maps the closed
        # mock venue literals (binance_spot_demo/binance_futures_demo) to their
        # quote currency. Read-only projection over review.mock_strategy_orders;
        # no HTTP/WS client, signing, credential or endpoint.
        "app/services/retro_v1/mock_experiments.py",
        # ROB-850 — paper evaluation references "Binance" as a view/source
        # identifier (ViewName.BINANCE_BROKER, ViewSource.BINANCE_DEMO_LEDGER).
        # No Binance HTTP/WS client or signed path is defined here.
        "app/models/paper_evaluation.py",
        "app/services/paper_evaluation/__init__.py",
        "app/services/paper_evaluation/contracts.py",
        "app/services/paper_evaluation/pnl.py",
        "app/services/paper_evaluation/scorecard.py",
        "app/services/paper_evaluation/service.py",
        # ROB-313 / ROB-315 — the scalp_trade_analytics ORM model lives under
        # app/models/. It is analytics-only persistence (no HTTP/WS, no signed
        # surface); "Binance" appears only in its docstring as the venue whose
        # Demo scalping round-trips it records. Same precedent as
        # binance_demo_order_ledger.py above. The model is registered in
        # app/models/__init__.py (one-line import).
        "app/models/scalp_trade_analytics.py",
        # ROB-315 — the scalping review-loop ORM model. Analytics/review
        # persistence only (no HTTP/WS, no signed surface); references Binance
        # solely via the ``binance_demo`` account-scope literal + docstring.
        "app/models/scalping_reviews.py",
        # ROB-307 PR4 — the Demo scalping scheduler/task orchestration lane,
        # the daily review automation, and the LLM decision-injection MCP
        # tool were removed (ROB-1147); their allow-list entries went with
        # them. The remaining executor/analytics/reference modules (still
        # allow-listed
        # below) are reused directly by the ROB-845 paper adapter, so they
        # were kept.
        # ROB-844 — scheduleless abandoned-root reconciliation orchestration.
        # The job only composes the existing in-package signed read clients with
        # the ledger reconciler; HMAC/HTTP remains inside the adapter package.
        # The task is a no-schedule, default-off wrapper and __init__ only
        # registers that task module.
        "app/jobs/binance_demo_root_reservation_reconciliation.py",
        "app/tasks/binance_demo_root_reservation_reconcile_tasks.py",
        "app/tasks/__init__.py",
        "app/core/config.py",
        # Phase 3 — registry.py conditionally imports the ROB-907 read-only
        # ledger status tool under settings.binance_demo_scalping_enabled;
        # references "Binance" only via the import path + settings flag name
        # (no HTTP/WS surface).
        "app/mcp_server/tooling/registry.py",
        # ROB-845 — canonical paper-execution contracts and evidence vocabulary.
        # These files mention Binance only as a capability/signal venue and
        # delegate to the isolated in-package Demo adapter. They contain no
        # Binance HTTP, signing, or API-key implementation.
        "app/services/alpaca_paper_order_application.py",
        "app/services/brokers/alpaca/paper_adapter.py",
        "app/services/brokers/capabilities.py",
        # ROB-1261 — shared broker-client-ID constraint vocabulary. It records
        # bounded identifier rules consumed by existing adapters, but contains
        # no Binance HTTP/WS, signing, credential, or endpoint behavior.
        "app/services/brokers/client_order_ids.py",
        # ROB-1261/ROB-1260 — the lane registry performs static validation of
        # caller-declared host/URL and symbolic credential-namespace strings, then may
        # invoke opaque caller-owned callbacks. It defines no Binance HTTP/WS transport,
        # signing, credential-value load, or direct endpoint call; actual transport
        # host/profile revalidation remains broker-owned.
        "app/services/mock_lane_registry.py",
        # ROB-1196 — declarative execution-outcome mapping table. Binance
        # appears only in broker/status/source-locator strings; this file has
        # no HTTP/WS, signing, credential, client, endpoint, or mutation code.
        "app/services/execution_outcomes/mapping_catalog.py",
        # Lazy composition root only registers the in-package Demo adapter; it
        # contains no Binance HTTP, signing, credential, or endpoint behavior.
        "app/services/brokers/paper/composition.py",
        "app/services/crypto_execution_mapping.py",
        "app/services/paper_approval_packet.py",
        # ROB-850 reads the already-persisted demo ledger and native quote
        # evidence for evaluation accounting. It has no HTTP, signing,
        # credential, endpoint, websocket, or mutation behavior.
        "app/services/paper_evaluation/evidence.py",
        # ROB-323 / ROB-325 — the operator Naver remote-debug audit's Chrome
        # CDP host allowlist. Contains NO Binance HTTP/WS/signed surface; it is
        # a strict 127.0.0.1:9222 allowlist and references "binance" only in a
        # docstring naming binance/spot_demo/host_allowlist as the design
        # precedent it mirrors (strict-equality, no wildcard). String reference
        # only — same class as the other entries here.
        "app/services/action_report/remote_debug_audit/host_allowlist.py",
        # ROB-907 — read-only binance_demo_ledger_status MCP tool. Reads the
        # already-persisted demo ledger exclusively through
        # BinanceDemoLedgerService (no repository import, no HTTP/WS client,
        # no signing, no credentials). References "Binance" only via the
        # module/tool name and the service import path. (registry.py's new
        # conditional import of this module needs no separate entry — it is
        # already allow-listed above for the Phase 3 handler import.)
        "app/mcp_server/tooling/binance_demo_ledger_status_read.py",
        # hk 8701: Spot Demo order MCP tool wrappers (strings and tool names
        # only; every request is made by the spot_demo execution client).
        "app/mcp_server/tooling/binance_demo_orders.py",
        # ROB-907 — route_request_lanes.py adds "binance_demo_ledger_status"
        # to READ_ONLY_ADVISORY_TOOLS: a bare tool-name string in a Python
        # set literal, not a Binance HTTP/WS/signed reference.
        "app/mcp_server/tooling/route_request_lanes.py",
        # §144차 — the /invest 매수 계획 board's discovery-gate metric reader.
        # It resolves the two metrics named by
        # ``market_rules.crypto.recovery_gate`` and reaches the long/short
        # figures ONLY through the already-allow-listed
        # ``fundamentals/_crypto.handle_get_long_short_ratio`` handler. No HTTP
        # client, URL, websocket, signing, credential, or mutation code lives
        # here; "Binance" appears in a docstring and one source-label string
        # naming which upstream the reading came from. String reference only —
        # same class as the other entries here.
        "app/services/invest_view_model/buy_plan/gate_inputs.py",
        # hk 7464 — level plans: "binance" is a closed market key (one of six
        # plan markets) and the producer imports the public reader
        # ``app/services/brokers/binance/public_daily`` (the one adapter
        # package). None of these modules defines an HTTP/WS client, signing,
        # credential or endpoint; the only network read goes through the
        # allow-listed public adapter.
        "app/routers/level_plans.py",
        "app/services/level_plans/held.py",
        "app/services/level_plans/producer.py",
        "app/services/level_plans/readers.py",
        "app/services/level_plans/rules.py",
        "app/services/level_plans/vocabulary.py",
        # hk 7464 — the level-plan table's market CHECK names "binance" as one
        # of six closed market keys. Persistence only: no HTTP/WS client,
        # signing, credential or endpoint.
        "app/models/level_plan.py",
        # hk 7457: DB-only scoring uses Binance as a market, product,
        # or venue label. These files contain no broker transport or signing.
        "app/services/candidate_scoring/changes.py",  # Stored market/venue keys only.
        "app/services/candidate_scoring/inputs.py",
        "app/services/candidate_scoring/non_price.py",
        "app/services/candidate_scoring/policy.py",
        "app/services/candidate_scoring/runs.py",
        # hk 7584 — the Binance USD-M daily store only names the venue label and
        # writes through the daily-candle repository. Its HTTP fetch and parse
        # live in app/services/brokers/binance/usdm_daily_klines.py (unsigned
        # GETs on the Futures Demo data host only).
        "app/services/candidate_scoring/usdm_daily.py",
        # hk 7850 — the USD-M position capture writer names the "binance-usdm"
        # broker and "binance" market labels and imports the in-package reader
        # (app/services/brokers/binance/usdm_position_snapshot.py). All signed
        # reads go through the existing P4 readiness client; this file defines
        # no HTTP/WS client, signing, credential, or endpoint behavior.
        "app/services/candidate_scoring/holdings_capture.py",
        # hk 7850 — the opaque account-series regex admits the
        # "binance-usdm:binance_usdm:<sha256>" series key. Stdlib `re` only;
        # no HTTP/WS client, signing, credential, or endpoint behavior.
        "app/services/account_value/identity.py",
        # hk 7590 — arm comparison and arm rules name the venue label "binance" in
        # their closed venue tables only. They have no HTTP or WS client.
        "app/services/candidate_scoring/arm_comparison.py",
        "app/services/candidate_scoring/arm_rules.py",
    }
)

# Symbol regex matches the function/method names Binance uses for signed
# endpoints. Adding any of these as a `def ...(` in the public adapter is a
# scope breach.
SIGNED_SYMBOL_RE = re.compile(
    r"\b(account|order|all_orders|my_trades|user_data_stream|"
    r"open_orders|cancel_order|transfer|asset|withdraw|deposit)\b\s*\(",
    re.IGNORECASE,
)


def _repo_root() -> pathlib.Path:
    # tests/services/brokers/binance/test_audit_no_signed_endpoints.py
    # parents[0]=binance, [1]=brokers, [2]=services, [3]=tests, [4]=repo root
    return pathlib.Path(__file__).resolve().parents[4]


# Shared safety may consume these broker-owned names without defining an adapter.
_P4_PUBLIC_IMPORTS = {
    "app.services.brokers.binance.usdm_live_pilot.config": {
        "INCOME_START",
        "P4_ACCOUNT_FINGERPRINT_ENV",
        "P4_EVENTS_TABLE",
        "P4_VENUE",
    },
    "app.services.brokers.binance.usdm_live_pilot.funding": {"p4_funding_covered"},
}


_ZONE_LADDER_IMPORTS = {
    "app.services.brokers.binance.spot_demo.mcp_orders": {
        "OrderRefused",
        "SymbolRules",
    },
    "app.services.brokers.binance.spot_demo.zone_ladder": {
        "ABORT",
        "VENUE",
        "CandleGap",
        "Evidence",
        "FillUnproven",
        "MarketData",
        "Orders",
        "Trade",
        "Unresolved",
        "grid",
        "make_leg",
        "require_confirm",
        "rules_for",
    },
}


def _has_broker_reference_beyond_imports(
    source: str,
    allowed_imports: dict[str, set[str]],
) -> bool:
    lines = source.splitlines(keepends=True)
    for node in ast.parse(source).body:
        if not isinstance(node, ast.ImportFrom) or node.level:
            continue
        allowed = allowed_imports.get(node.module or "", set())
        if not all(
            alias.name in allowed and alias.asname is None for alias in node.names
        ):
            continue
        segment = ast.get_source_segment(source, node)
        if segment is None or node.end_lineno is None:
            continue
        whole_lines = "".join(lines[node.lineno - 1 : node.end_lineno])
        if whole_lines.strip() == segment:
            lines[node.lineno - 1 : node.end_lineno] = [""] * (
                node.end_lineno - node.lineno + 1
            )
    return "binance" in "".join(lines).lower()


def _p7_boundary_is_only_routing(path: str, source: str) -> bool:
    """The P7 router delegates all exchange I/O to its isolated client."""
    if path != "app/routers/binance_spot_pilot.py":
        return False
    for line in source.splitlines():
        lower = line.lower()
        if "binance" not in lower:
            continue
        if "://" in lower or "x-mbx-apikey" in lower:
            return False
        if not any(
            token in lower
            for token in (
                "binance_spot_pilot",
                "binance_spot_live_pilot",
                "binance-spot-pilot",
                "brokers.binance.spot_live_pilot",
                "binance spot manual pilot",
            )
        ):
            return False
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import) and any(
            alias.name.split(".")[0] in {"httpx", "aiohttp", "requests"}
            for alias in node.names
        ):
            return False
        if isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] in {
            "httpx",
            "aiohttp",
            "requests",
        }:
            return False
    return True


def _p7_shared_safety_is_only_projection(path: str, source: str) -> bool:
    if path not in {
        "app/services/pilot_safety/journal_pnl.py",
        "app/services/pilot_safety/kill_store.py",
    }:
        return False
    allowed = {
        **_P4_PUBLIC_IMPORTS,
        "app.services.brokers.binance.spot_live_pilot.projection": {"project"},
    }
    source = source.replace("review.binance_spot_pilot_events", "review.p7_events")
    return not _has_broker_reference_beyond_imports(source, allowed)


def test_p7_boundary_does_not_hide_transport_or_other_broker_references() -> None:
    path = "app/routers/binance_spot_pilot.py"
    assert _p7_boundary_is_only_routing(path, 'TOKEN = "BINANCE_SPOT_PILOT_TOKEN"')
    assert not _p7_boundary_is_only_routing(
        path, 'url = "https://api.binance.com/api/v3/order"'
    )
    assert not _p7_boundary_is_only_routing(
        path, 'import httpx\nTOKEN = "BINANCE_SPOT_PILOT_TOKEN"'
    )
    safety = "app/services/pilot_safety/journal_pnl.py"
    assert _p7_shared_safety_is_only_projection(
        safety, 'TABLE = "review.binance_spot_pilot_events"'
    )
    assert not _p7_shared_safety_is_only_projection(
        safety, 'URL = "https://fapi.binance.com/fapi/v1/order"'
    )


def test_p4_import_does_not_hide_other_broker_references() -> None:
    public_import = (
        "from app.services.brokers.binance.usdm_live_pilot.funding "
        "import p4_funding_covered\n"
    )
    assert not _has_broker_reference_beyond_imports(public_import, _P4_PUBLIC_IMPORTS)
    assert _has_broker_reference_beyond_imports(
        public_import + 'URL = "https://fapi.binance.com/fapi/v1/fundingRate"\n',
        _P4_PUBLIC_IMPORTS,
    )
    assert _has_broker_reference_beyond_imports(
        "from app.services.brokers.binance.usdm_live_pilot.readiness import ReadyAccount\n",
        _P4_PUBLIC_IMPORTS,
    )


def test_only_one_binance_package_path_exists() -> None:
    repo_root = _repo_root()
    result = subprocess.run(
        ["grep", "-rln", "-i", "binance", "--include=*.py", "app/"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=False,
    )
    paths = {line.strip() for line in result.stdout.splitlines() if line.strip()}
    unexpected: set[str] = set()
    for path in paths:
        # Path is allowed if it starts with one of the allowed package paths,
        # or if it's an explicitly-tracked legacy file.
        if any(
            path.startswith(allowed + "/") or path == allowed
            for allowed in ALLOWED_PACKAGE_PATHS
        ):
            continue
        if path in ALLOWED_LEGACY_FILES:
            continue
        if _p7_boundary_is_only_routing(path, (repo_root / path).read_text()):
            continue
        if _p7_shared_safety_is_only_projection(path, (repo_root / path).read_text()):
            continue
        allowed_imports = (
            _ZONE_LADDER_IMPORTS
            if path == "app/services/zone_ladder_mock/runner.py"
            else _P4_PUBLIC_IMPORTS
        )
        if _has_broker_reference_beyond_imports(
            (repo_root / path).read_text(), allowed_imports
        ):
            unexpected.add(path)
    assert not unexpected, (
        f"Unexpected Binance code locations: {sorted(unexpected)}. "
        "ROB-285 invariant: new Binance HTTP/WS code lives in "
        "app/services/brokers/binance/ ONLY. If you intentionally added a new "
        "file referencing Binance, extend ALLOWED_LEGACY_FILES (for string "
        "references) or ALLOWED_PACKAGE_PATHS (for adapter code) in this test "
        "and justify in the PR description."
    )


def test_no_signed_endpoint_surface_in_binance_public_package() -> None:
    """ROB-285 public-adapter invariant — extended by ROB-286 and ROB-296.

    The signed-endpoint vocabulary (``order``, ``cancel_order``, etc.) is
    permitted ONLY inside the isolated signed sub-packages:
      * ``app/services/brokers/binance/testnet/`` (ROB-286 — Spot Testnet, deleted in ROB-298)
      * ``app/services/brokers/binance/spot_demo/`` (ROB-296 — Spot Demo)
      * ``app/services/brokers/binance/futures_demo/`` (ROB-298 PR 2 — Futures Demo)
      * ``app/services/brokers/binance/trend/`` (hk 4719 — the TREND-TSMOM-v1
        Futures Demo lane's own signed adapter, same class as h5/. Its
        ``cancel_order``/``set_leverage``/``order_test`` defs are fail-closed
        overrides; ``submit_order`` is the lane's single gated send site and
        lives only in ``trend/executor.py``, which a static test pins).
    Anywhere else under ``app/services/brokers/binance/`` is the
    read-only public adapter and must not gain signed surface.
    """
    repo_root = _repo_root()
    pkg = repo_root / "app" / "services" / "brokers" / "binance"
    if not pkg.exists():
        # Until Task 4 introduces the package, this is fine.
        return
    isolated_signed_pkgs = (
        pkg / "testnet",
        pkg / "spot_demo",
        pkg / "futures_demo",
        # hk 4719 — TREND-TSMOM-v1 Futures Demo lane (same class as h5/).
        pkg / "trend",
    )
    offenders: list[tuple[pathlib.Path, int, str]] = []
    for py_file in pkg.rglob("*.py"):
        # hk 8926: the separately gated P7 client is the only new signed file.
        if py_file == pkg / "spot_live_pilot" / "client.py":
            continue
        # ROB-286 + ROB-296 + ROB-298 PR 2: skip the isolated signed sub-packages
        # — signed methods legitimately live there.
        skip = False
        for signed_pkg in isolated_signed_pkgs:
            try:
                py_file.relative_to(signed_pkg)
                skip = True
                break
            except ValueError:
                continue
        if skip:
            continue
        for lineno, line in enumerate(py_file.read_text().splitlines(), 1):
            if SIGNED_SYMBOL_RE.search(line) and "def " in line:
                offenders.append((py_file, lineno, line.strip()))
    assert not offenders, (
        f"Signed-endpoint method names found in Binance public adapter: "
        f"{offenders}. ROB-285 public adapter must not expose signed-endpoint "
        "surface. Signed methods are allowed ONLY inside binance/testnet/, "
        "binance/spot_demo/, or binance/futures_demo/. If a name collision is "
        "unavoidable, rename or justify in PR description and update "
        "SIGNED_SYMBOL_RE."
    )


def test_no_api_key_header_constants_in_binance_public_package() -> None:
    """ROB-285 invariant — extended by ROB-286 and ROB-296.

    The ``X-MBX-APIKEY`` header constant is permitted ONLY inside the
    isolated signed sub-packages:
      * ``app/services/brokers/binance/testnet/`` (ROB-286 — Spot Testnet, deleted in ROB-298)
      * ``app/services/brokers/binance/spot_demo/`` (ROB-296 — Spot Demo)
      * ``app/services/brokers/binance/futures_demo/`` (ROB-298 PR 2 — Futures Demo)
      * ``usdm_live_pilot/signing.py`` (hk 7393 and hk 8924 — shared live signer)
    Anywhere else under ``app/services/brokers/binance/`` is the
    read-only public adapter and must not reference this header.
    """
    repo_root = _repo_root()
    pkg = repo_root / "app" / "services" / "brokers" / "binance"
    if not pkg.exists():
        return
    isolated_signed_pkgs = (pkg / "testnet", pkg / "spot_demo", pkg / "futures_demo")
    forbidden = "X-MBX-APIKEY"
    offenders: list[str] = []
    live_signer = pkg / "usdm_live_pilot" / "signing.py"
    p7_client = pkg / "spot_live_pilot" / "client.py"
    for py_file in pkg.rglob("*.py"):
        if py_file in {live_signer, p7_client}:
            continue
        # ROB-286 + ROB-296 + ROB-298 PR 2: signed transports may legitimately
        # reference the header.
        skip = False
        for signed_pkg in isolated_signed_pkgs:
            try:
                py_file.relative_to(signed_pkg)
                skip = True
                break
            except ValueError:
                continue
        if skip:
            continue
        if forbidden in py_file.read_text():
            offenders.append(str(py_file))
    assert not offenders, (
        f"X-MBX-APIKEY header constant found in: {offenders}. "
        "Public adapter must never construct API-key headers. The header "
        "is permitted only inside app/services/brokers/binance/testnet/, "
        "app/services/brokers/binance/spot_demo/, or "
        "app/services/brokers/binance/futures_demo/, or the shared Binance live signer. The transport event hook "
        "checks for this header at request time as defense in depth; the "
        "source itself must not reference it."
    )
