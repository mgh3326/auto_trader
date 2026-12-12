"""Registry and ordered-playbook drift guards for route_request.

Forces every DEFAULT-profile tool into exactly one of two disjoint buckets
(READ_ONLY_ADVISORY_TOOLS vs MUTATION_TOOLS): a new unclassified tool makes the
partition non-total and fails CI (the silent-drift guard the issue requires,
motivated by the trade_profile tools that sat unregistered for months). Lane
membership is validated in order against the playbook. ROB-1045 also partitions
the legacy mutation bucket into explicit action classes so a new direct broker
mutation cannot silently become route-allowed.
"""

from __future__ import annotations

import re
from itertools import combinations
from pathlib import Path
from typing import Any, cast

import yaml

from app.core.config import settings
from app.mcp_server.profiles import McpProfile
from app.mcp_server.tooling.alpaca_paper import ALPACA_PAPER_READONLY_TOOL_NAMES
from app.mcp_server.tooling.alpaca_paper_automated_orders import (
    ALPACA_PAPER_AUTOMATED_TOOL_NAMES,
)
from app.mcp_server.tooling.alpaca_paper_preview import ALPACA_PAPER_PREVIEW_TOOL_NAMES
from app.mcp_server.tooling.market_quote_snapshot_tools import (
    MARKET_QUOTE_SNAPSHOT_TOOL_NAMES,
)
from app.mcp_server.tooling.order_proposal_tools import ORDER_PROPOSAL_TOOL_NAMES
from app.mcp_server.tooling.orders_kiwoom_us_variants import (
    KIWOOM_MOCK_US_MUTATION_TOOL_NAMES,
    KIWOOM_MOCK_US_READ_TOOL_NAMES,
)
from app.mcp_server.tooling.proposal_revalidate_registration import (
    PROPOSAL_REVALIDATE_TOOL_NAMES,
)
from app.mcp_server.tooling.registry import register_all_tools
from app.mcp_server.tooling.route_request_lanes import (
    ALL_KNOWN_TOOLS,
    DIRECT_BROKER_MUTATION_TOOLS,
    HARNESS_DENIED_MARKET_RELIEF,
    HARNESS_DENIED_TOOLS,
    LANE_SEQUENCES,
    MARKET_EXTRA_ALLOWED,
    MUTATION_TOOLS,
    ORDER_PROPOSAL_READ_TOOLS,
    PERSISTENCE_TOOLS,
    PREVIEW_REVALIDATION_TOOLS,
    PROPOSAL_LED_TOOLS,
    PROPOSAL_LIFECYCLE_TOOLS,
    READ_ONLY_ADVISORY_TOOLS,
    RECONCILE_TOOLS,
    RESERVE_NET_CONSUMER_TOOLS,
    STATUS_HELPER_TOOLS,
    VALID_MARKETS,
    ordered_lane_tool_names,
)
from app.mcp_server.tooling.us_dual_paper import US_DUAL_PAPER_TOOL_NAMES
from tests._mcp_tooling_support import DummyMCP

_PLAYBOOK_PATH = (
    Path(__file__).resolve().parents[1]
    / "docs"
    / "playbooks"
    / "trading-decision-playbook.md"
)
_YAML_BLOCK_RE = re.compile(r"```yaml\n(.*?)```", re.DOTALL)


def _default_tools() -> set[str]:
    mcp = DummyMCP()
    register_all_tools(cast(Any, mcp), profile=McpProfile.DEFAULT)
    return set(mcp.tools.keys())


def _collect_tool_refs(node: Any) -> list[str]:
    found: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "tool" and isinstance(value, str):
                found.append(value)
            else:
                found.extend(_collect_tool_refs(value))
    elif isinstance(node, list):
        for item in node:
            found.extend(_collect_tool_refs(item))
    return found


def _playbook_lane_tools() -> dict[str, list[str]]:
    text = _PLAYBOOK_PATH.read_text(encoding="utf-8")
    per_lane: dict[str, list[str]] = {}
    for block in _YAML_BLOCK_RE.findall(text):
        parsed = yaml.safe_load(block)
        if isinstance(parsed, dict) and isinstance(parsed.get("lanes"), dict):
            for lane, body in parsed["lanes"].items():
                per_lane.setdefault(lane, []).extend(_collect_tool_refs(body))
    return per_lane


def test_buckets_are_disjoint():
    assert READ_ONLY_ADVISORY_TOOLS.isdisjoint(MUTATION_TOOLS)
    assert KIWOOM_MOCK_US_READ_TOOL_NAMES <= READ_ONLY_ADVISORY_TOOLS
    assert KIWOOM_MOCK_US_MUTATION_TOOL_NAMES <= MUTATION_TOOLS
    assert "discover_buy_candidates_fanout" in READ_ONLY_ADVISORY_TOOLS
    assert "discover_buy_candidates_fanout" not in MUTATION_TOOLS
    assert "evaluate_buy_gate_ab_shadow" in READ_ONLY_ADVISORY_TOOLS
    assert "evaluate_buy_gate_ab_shadow" not in MUTATION_TOOLS
    assert "evaluate_buy_gate_ab_shadow_v2" in READ_ONLY_ADVISORY_TOOLS
    assert "evaluate_buy_gate_ab_shadow_v2" not in MUTATION_TOOLS
    assert "decision_table_validate" in HARNESS_DENIED_TOOLS
    assert "decision_table_validate" in MUTATION_TOOLS
    assert "decision_table_validate" not in READ_ONLY_ADVISORY_TOOLS
    assert "get_intraday_investor_flow" in HARNESS_DENIED_TOOLS
    assert "get_intraday_investor_flow" in MUTATION_TOOLS
    assert "get_intraday_investor_flow" not in READ_ONLY_ADVISORY_TOOLS
    assert "get_upbit_altseason" in HARNESS_DENIED_TOOLS
    assert "get_upbit_altseason" in MUTATION_TOOLS
    assert "get_upbit_altseason" not in READ_ONLY_ADVISORY_TOOLS
    assert "kis_live_get_order_history" in HARNESS_DENIED_TOOLS
    assert "kis_live_get_order_history" in MUTATION_TOOLS
    assert "kis_live_get_order_history" not in READ_ONLY_ADVISORY_TOOLS
    assert "decision_table_apply" in PERSISTENCE_TOOLS
    assert "decision_table_apply" in MUTATION_TOOLS
    assert "decision_table_apply" not in READ_ONLY_ADVISORY_TOOLS
    for name in ("get_kr_market_snapshot", "run_kr_screener", "get_kr_grades"):
        assert name in PERSISTENCE_TOOLS
        assert name in MUTATION_TOOLS
        assert name not in READ_ONLY_ADVISORY_TOOLS
    for name in (
        "get_kr_screener_presets",
        "get_kr_screener_run",
        "get_kr_market_temperature",
        "get_technical_rating",
        "get_kr_signals",
        "get_sector_strength",
    ):
        assert name in READ_ONLY_ADVISORY_TOOLS
        assert name not in MUTATION_TOOLS


def test_mutation_action_taxonomy_is_disjoint_and_total():
    action_classes = (
        DIRECT_BROKER_MUTATION_TOOLS,
        PROPOSAL_LED_TOOLS,
        PROPOSAL_LIFECYCLE_TOOLS,
        RESERVE_NET_CONSUMER_TOOLS,
        PERSISTENCE_TOOLS,
        PREVIEW_REVALIDATION_TOOLS,
        RECONCILE_TOOLS,
        STATUS_HELPER_TOOLS,
        HARNESS_DENIED_TOOLS,
    )
    for left, right in combinations(action_classes, 2):
        assert left.isdisjoint(right)
    assert frozenset().union(*action_classes) == MUTATION_TOOLS

    direct_name_candidates = {
        name
        for name in MUTATION_TOOLS
        if any(
            marker in name
            for marker in (
                "place_order",
                "modify_order",
                "cancel_order",
                "submit_order",
                "submit_decision",
                "execute_report",
                "place_limit_order",
                "cancel_pending_order",
            )
        )
    }
    assert direct_name_candidates == DIRECT_BROKER_MUTATION_TOOLS


def test_registered_direct_surfaces_are_classified_across_route_profiles(
    monkeypatch,
):
    monkeypatch.setattr(settings, "alpaca_paper_default_tools_enabled", True)
    monkeypatch.setattr(settings, "binance_demo_scalping_enabled", True)

    direct_markers = (
        "place_order",
        "modify_order",
        "cancel_order",
        "submit_order",
        "submit_decision",
        "execute_report",
        "place_limit_order",
        "cancel_pending_order",
    )
    for profile in McpProfile:
        mcp = DummyMCP()
        register_all_tools(cast(Any, mcp), profile=profile)
        if "route_request" not in mcp.tools:
            continue
        registered_direct = {
            name
            for name in mcp.tools
            if any(marker in name for marker in direct_markers)
        }
        assert registered_direct <= DIRECT_BROKER_MUTATION_TOOLS, (
            f"{profile.value} has unclassified direct mutations: "
            f"{sorted(registered_direct - DIRECT_BROKER_MUTATION_TOOLS)}"
        )

    assert "alpaca_paper_automated_submit_order" in DIRECT_BROKER_MUTATION_TOOLS
    assert "alpaca_paper_automated_preview_order" in PREVIEW_REVALIDATION_TOOLS
    assert ALPACA_PAPER_AUTOMATED_TOOL_NAMES <= MUTATION_TOOLS


def test_every_default_tool_is_classified():
    default = _default_tools()
    unclassified = default - ALL_KNOWN_TOOLS
    assert not unclassified, (
        "new DEFAULT-profile tool(s) not assigned to a route_request bucket "
        "(add to READ_ONLY_ADVISORY_TOOLS or the appropriate mutation set): "
        f"{sorted(unclassified)}"
    )


def test_every_proposal_enabled_default_tool_is_classified(
    monkeypatch,
):
    monkeypatch.setattr(settings, "ORDER_PROPOSALS_ENABLED", True)
    default = _default_tools()

    assert ORDER_PROPOSAL_TOOL_NAMES <= default
    assert PROPOSAL_REVALIDATE_TOOL_NAMES <= default
    assert "toss_proposal_accounts" in default
    assert "toss_proposal_accounts" in READ_ONLY_ADVISORY_TOOLS
    # #883: the sweep's typed parking_exclusion read rides the same gate.
    assert "get_parking_exclusion" in default
    assert "get_parking_exclusion" in READ_ONLY_ADVISORY_TOOLS
    assert "get_parking_exclusion" not in MUTATION_TOOLS
    assert default <= ALL_KNOWN_TOOLS
    assert ORDER_PROPOSAL_TOOL_NAMES | PROPOSAL_REVALIDATE_TOOL_NAMES == (
        ORDER_PROPOSAL_READ_TOOLS
        | PROPOSAL_LED_TOOLS
        | PROPOSAL_LIFECYCLE_TOOLS
        | RESERVE_NET_CONSUMER_TOOLS
    )
    assert ORDER_PROPOSAL_READ_TOOLS <= READ_ONLY_ADVISORY_TOOLS
    assert PROPOSAL_REVALIDATE_TOOL_NAMES <= PROPOSAL_LIFECYCLE_TOOLS
    assert (
        PROPOSAL_LED_TOOLS | PROPOSAL_LIFECYCLE_TOOLS | RESERVE_NET_CONSUMER_TOOLS
        <= MUTATION_TOOLS
    )


def test_read_only_bucket_has_no_phantom_tools():
    # A classified read-only tool that no longer registers = rename/removal drift.
    # Tolerate flag-gated read-only tools that are absent at default settings.
    default = _default_tools()
    _FLAG_GATED_OR_OPTIONAL: set[str] = {
        "analysis_bundle_create",
        "analysis_bundle_get",
        # ROB-907: gated by settings.binance_demo_scalping_enabled (default off).
        "binance_demo_ledger_status",
        # ROB-908: Alpaca paper read/preview/us_dual surface, gated by
        # settings.alpaca_paper_default_tools_enabled (default off).
        *ALPACA_PAPER_READONLY_TOOL_NAMES,
        *ALPACA_PAPER_PREVIEW_TOOL_NAMES,
        *US_DUAL_PAPER_TOOL_NAMES,
        *KIWOOM_MOCK_US_READ_TOOL_NAMES,
        *MARKET_QUOTE_SNAPSHOT_TOOL_NAMES,
        *ORDER_PROPOSAL_READ_TOOLS,
        "toss_proposal_accounts",
        # #883: cash-sweep parking_exclusion read, gated by
        # settings.ORDER_PROPOSALS_ENABLED (default off) like the proposal
        # surface it supports.
        "get_parking_exclusion",
        # hk 7356: gated by settings.upbit_exec_candidates_enabled (default off).
        "get_upbit_exec_candidates",
        # hk 8747: candidate-scoring MCP readers are absent when the feature gate is off.
        "get_kr_screener_presets",
        "get_kr_screener_run",
        "get_kr_market_temperature",
        "get_technical_rating",
        "get_kr_signals",
    }
    phantom = READ_ONLY_ADVISORY_TOOLS - default - _FLAG_GATED_OR_OPTIONAL
    assert not phantom, (
        f"READ_ONLY_ADVISORY_TOOLS references unregistered tools: {sorted(phantom)}"
    )


def test_partition_is_total_at_default_settings():
    default = _default_tools()
    assert default == (READ_ONLY_ADVISORY_TOOLS | MUTATION_TOOLS) & default


def test_harness_denied_tools_partition_is_exact_and_registered():
    # hk #678 / #828: the harness-denied tools stay DEFAULT-registered for
    # non-route consumers, but the route contract carries them as a disjoint
    # denied bucket — still classified (partition stays total), never read-only.
    assert HARNESS_DENIED_TOOLS == {
        "decision_table_validate",
        "get_intraday_investor_flow",
        "get_upbit_altseason",
        "kis_live_get_daily_orders",
        "kis_live_get_order_history",
    }
    assert HARNESS_DENIED_TOOLS <= MUTATION_TOOLS
    assert HARNESS_DENIED_TOOLS.isdisjoint(READ_ONLY_ADVISORY_TOOLS)
    assert HARNESS_DENIED_TOOLS <= _default_tools()


def test_harness_denied_market_relief_is_exact_and_crypto_only():
    # Q-58 / task #911: only get_upbit_altseason is re-admitted, and only on the
    # crypto live harness. The relieved name must stay a subset of the denied
    # bucket (it keeps its MUTATION_TOOLS partition seat) and a valid market.
    assert HARNESS_DENIED_MARKET_RELIEF == {
        "crypto": frozenset({"get_upbit_altseason"})
    }
    relieved = frozenset().union(*HARNESS_DENIED_MARKET_RELIEF.values())
    assert relieved <= HARNESS_DENIED_TOOLS
    assert set(HARNESS_DENIED_MARKET_RELIEF) <= VALID_MARKETS


def test_market_extra_allowed_is_exact_and_kr_us_only():
    # hk 1040 (operator 10-16 dr-1040-1 A): only the Toss buying-power read is
    # supplemented, only on kr/us.  It keeps its MUTATION_TOOLS partition seat
    # as a STATUS_HELPER read and is none of the broker-mutating, preview,
    # reconcile or harness-denied classes.
    assert MARKET_EXTRA_ALLOWED == {
        "kr": frozenset({"toss_get_orderable_cash"}),
        "us": frozenset({"toss_get_orderable_cash"}),
    }
    supplemented = frozenset().union(*MARKET_EXTRA_ALLOWED.values())
    assert supplemented <= STATUS_HELPER_TOOLS
    assert supplemented <= MUTATION_TOOLS
    assert supplemented.isdisjoint(DIRECT_BROKER_MUTATION_TOOLS)
    assert supplemented.isdisjoint(PREVIEW_REVALIDATION_TOOLS)
    assert supplemented.isdisjoint(RECONCILE_TOOLS)
    assert supplemented.isdisjoint(HARNESS_DENIED_TOOLS)
    assert set(MARKET_EXTRA_ALLOWED) <= VALID_MARKETS - {"crypto"}


def test_lane_sequences_match_playbook_in_exact_order():
    playbook = _playbook_lane_tools()
    for lane in LANE_SEQUENCES:
        assert lane in playbook, f"lane {lane!r} missing from playbook"
        assert ordered_lane_tool_names(lane) == playbook[lane], (
            f"lane {lane!r} drifted from playbook: "
            f"code={ordered_lane_tool_names(lane)} playbook={playbook[lane]}"
        )
        assert len(playbook[lane]) == len(set(playbook[lane])), (
            f"lane {lane!r} has duplicate playbook steps: {playbook[lane]}"
        )


def test_lane_tools_registered_in_proposal_enabled_default(monkeypatch):
    monkeypatch.setattr(settings, "ORDER_PROPOSALS_ENABLED", True)
    default = _default_tools()
    for lane in LANE_SEQUENCES:
        missing = set(ordered_lane_tool_names(lane)) - default
        assert not missing, (
            f"lane {lane!r} references unregistered tools: {sorted(missing)}"
        )


def test_gated_upbit_exec_candidates_tool_is_classified_advisory():
    # hk 7356: the gate is off by default, so the DEFAULT sweep above never sees
    # this tool; classify it explicitly.
    from app.mcp_server.tooling.upbit_exec_candidates_registration import (
        UPBIT_EXEC_CANDIDATES_TOOL_NAMES,
    )

    assert UPBIT_EXEC_CANDIDATES_TOOL_NAMES <= READ_ONLY_ADVISORY_TOOLS
    assert UPBIT_EXEC_CANDIDATES_TOOL_NAMES.isdisjoint(MUTATION_TOOLS)
