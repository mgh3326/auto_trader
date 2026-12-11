from __future__ import annotations

from itertools import combinations

import pytest

from app.mcp_server.tooling import route_request_lanes as L


def _fake_thresholds(market: str, lane: str, *, empty: bool = False) -> dict:
    return {
        "market": market,
        "lane": lane,
        "version": "V",
        "content_hash": "H",
        "thresholds": {} if empty else {"screen.rsi_max": {"value": 45}},
    }


_VERSION = {"version": "V", "content_hash": "H"}
_ALL = set(L.ALL_KNOWN_TOOLS)
_PROPOSAL_FIELDS = {
    "version",
    "state",
    "execution_mode",
    "execution_ready",
    "proposal_tool",
    "approval_channel",
    "human_approval_required",
    "preview_owner",
    "reconcile_requirement",
    "required_tools",
    "missing_required_tools",
}
_EXPECTED_LANES = {
    "buy_analysis": ("buy", "proposal_led"),
    "profit_taking": ("sell", "proposal_led"),
    "discovery": ("discovery", "legacy_direct"),
    "market_brief": ("bootstrap", "read_only"),
}


def _plan(
    intent: str,
    market: str,
    *,
    registered: set[str] | None = None,
    purpose: str | None = None,
) -> dict:
    lane = L.INTENT_TO_LANE[intent]
    return L.build_route_plan(
        intent,
        market,
        registered_tools=_ALL if registered is None else registered,
        verdict_thresholds=_fake_thresholds(market, lane, empty=lane == "bootstrap"),
        policy_version=_VERSION,
        purpose=purpose,
    )


def _step_tools(plan: dict) -> list[str]:
    return [step["tool"] for step in plan["standard_tool_sequence"]]


def test_intent_to_lane_covers_all_four_intents():
    assert L.INTENT_TO_LANE == {
        "buy_analysis": "buy",
        "profit_taking": "sell",
        "discovery": "discovery",
        "market_brief": "bootstrap",
    }


def test_action_taxonomy_is_disjoint_and_total():
    action_classes = (
        L.DIRECT_BROKER_MUTATION_TOOLS,
        L.PROPOSAL_LED_TOOLS,
        L.PROPOSAL_LIFECYCLE_TOOLS,
        L.RESERVE_NET_CONSUMER_TOOLS,
        L.PERSISTENCE_TOOLS,
        L.PREVIEW_REVALIDATION_TOOLS,
        L.RECONCILE_TOOLS,
        L.STATUS_HELPER_TOOLS,
        L.HARNESS_DENIED_TOOLS,
    )
    for left, right in combinations(action_classes, 2):
        assert left.isdisjoint(right)
    assert frozenset().union(*action_classes) == L.MUTATION_TOOLS
    assert L.READ_ONLY_ADVISORY_TOOLS.isdisjoint(L.MUTATION_TOOLS)
    assert L.ALL_KNOWN_TOOLS == L.READ_ONLY_ADVISORY_TOOLS | L.MUTATION_TOOLS
    assert L.ORDER_PROPOSAL_READ_TOOLS <= L.READ_ONLY_ADVISORY_TOOLS
    assert L.PROPOSAL_LED_TOOLS == {"order_proposal_create"}
    assert L.PERSISTENCE_TOOLS == {
        "decision_table_apply",
        "get_kr_market_snapshot",
        "run_kr_screener",
        "get_kr_grades",
    }
    assert L.HARNESS_DENIED_TOOLS == {
        "decision_table_validate",
        "get_intraday_investor_flow",
        "get_upbit_altseason",
        "kis_live_get_daily_orders",
        "kis_live_get_order_history",
    }


def test_account_cleanup_route_allows_only_preflighted_alpaca_submit():
    plan = _plan(
        "profit_taking",
        "us",
        purpose=L.ACCOUNT_CLEANUP_PURPOSE,
    )
    direct = L.ACCOUNT_CLEANUP_DIRECT_TOOL

    assert plan["success"] is True
    assert plan["purpose"] == L.ACCOUNT_CLEANUP_PURPOSE
    assert plan["route_contract"]["version"] == "cleanup-reduce-only-v1"
    assert plan["route_contract"]["execution_mode"] == "cleanup_reduce_only"
    assert plan["route_contract"]["required_tools"] == sorted(
        L.ACCOUNT_CLEANUP_REQUIRED_TOOLS
    )
    assert _step_tools(plan) == [step["tool"] for step in L.ACCOUNT_CLEANUP_SEQUENCE]
    assert direct in plan["allowed_tools"]
    assert direct not in plan["blocked_actions"]
    assert (L.DIRECT_BROKER_MUTATION_TOOLS - {direct}) & _ALL <= set(
        plan["blocked_actions"]
    )


def test_account_cleanup_route_fails_closed_without_preflight_tool():
    registered = _ALL - {"alpaca_paper_execution_preflight_check"}
    plan = _plan(
        "profit_taking",
        "us",
        registered=registered,
        purpose=L.ACCOUNT_CLEANUP_PURPOSE,
    )

    assert plan["success"] is False
    assert plan["error"] == "required_route_tool_unavailable"
    assert (
        "alpaca_paper_execution_preflight_check"
        in plan["route_contract"]["missing_required_tools"]
    )
    assert L.ACCOUNT_CLEANUP_DIRECT_TOOL not in plan["allowed_tools"]
    assert L.ACCOUNT_CLEANUP_DIRECT_TOOL in plan["blocked_actions"]
    assert L.ACCOUNT_CLEANUP_DIRECT_TOOL not in _step_tools(plan)


@pytest.mark.parametrize(
    ("intent", "expected_lane", "execution_mode"),
    [
        (intent, lane, execution_mode)
        for intent, (lane, execution_mode) in _EXPECTED_LANES.items()
    ],
)
@pytest.mark.parametrize("market", ["kr", "us", "crypto"])
def test_route_semantic_contract_matrix(
    intent: str,
    expected_lane: str,
    execution_mode: str,
    market: str,
):
    plan = _plan(intent, market)
    sequence = plan["standard_tool_sequence"]
    steps = _step_tools(plan)
    contract = plan["route_contract"]

    assert plan["success"] is True
    assert plan["degraded"] is False
    assert plan["intent"] == intent
    assert plan["lane"] == expected_lane
    assert plan["market"] == market
    assert plan["policy_version"] == _VERSION
    assert set(contract) == _PROPOSAL_FIELDS
    assert contract["version"] == "proposal-led-v1"
    assert contract["state"] == "ready"
    assert contract["execution_mode"] == execution_mode
    assert contract["execution_ready"] is True
    assert [step["step"] for step in sequence] == list(range(1, len(steps) + 1))
    assert steps == [
        tool
        for tool in L.ordered_lane_tool_names(expected_lane)
        if tool not in _denied_for_market(market)
    ]
    assert len(steps) == len(set(steps))
    assert set(plan["allowed_tools"]).isdisjoint(plan["blocked_actions"])
    assert plan["blocked_actions_basis"] == "live_registered_surface"

    registered_direct = L.DIRECT_BROKER_MUTATION_TOOLS & _ALL
    if expected_lane in {"buy", "sell"}:
        assert contract == {
            "version": "proposal-led-v1",
            "state": "ready",
            "execution_mode": "proposal_led",
            "execution_ready": True,
            "proposal_tool": "order_proposal_create",
            "approval_channel": "telegram",
            "human_approval_required": True,
            "preview_owner": "proposal_revalidation",
            "reconcile_requirement": "broker_evidence",
            "required_tools": ["order_proposal_create"],
            "missing_required_tools": [],
        }
        assert steps.count("order_proposal_create") == 1
        assert steps[-1] == "order_proposal_create"
        assert "order_proposal_create" in plan["allowed_tools"]
        assert registered_direct <= set(plan["blocked_actions"])
        assert registered_direct.isdisjoint(plan["allowed_tools"])
        assert registered_direct.isdisjoint(steps)
    elif expected_lane == "discovery":
        assert contract["proposal_tool"] is None
        assert contract["approval_channel"] == "not_applicable"
        assert contract["human_approval_required"] is False
        assert contract["preview_owner"] == "lane_operator"
        assert contract["reconcile_requirement"] == "legacy_unspecified"
        assert contract["required_tools"] == []
        assert contract["missing_required_tools"] == []
        # Operator decision: discovery is explicitly out of ROB-1045 scope.
        assert "toss_place_order" in steps
        assert "toss_place_order" in plan["allowed_tools"]
        assert "toss_place_order" not in plan["blocked_actions"]
    else:
        assert contract["proposal_tool"] is None
        assert contract["approval_channel"] == "not_applicable"
        assert contract["human_approval_required"] is False
        assert contract["preview_owner"] == "not_applicable"
        assert contract["reconcile_requirement"] == "not_applicable"
        assert contract["required_tools"] == []
        assert contract["missing_required_tools"] == []
        # Market relief (Q-58) un-blocks the re-admitted tool on crypto, and
        # the hk 1040 market supplement un-blocks toss_get_orderable_cash on
        # kr/us.
        relieved = L.HARNESS_DENIED_MARKET_RELIEF.get(
            market, frozenset()
        ) | L.MARKET_EXTRA_ALLOWED.get(market, frozenset())
        assert set(plan["blocked_actions"]) == (L.MUTATION_TOOLS & _ALL) - (
            relieved & set(plan["allowed_tools"])
        )


@pytest.mark.parametrize("intent", ["buy_analysis", "profit_taking"])
@pytest.mark.parametrize("market", ["kr", "us", "crypto"])
def test_proposal_tool_missing_fails_closed(
    intent: str,
    market: str,
):
    registered = _ALL - {"order_proposal_create"}
    plan = _plan(intent, market, registered=registered)
    steps = _step_tools(plan)

    assert plan["success"] is False
    assert plan["error"] == "required_route_tool_unavailable"
    assert plan["degraded"] is True
    assert plan["route_contract"]["state"] == "degraded"
    assert plan["route_contract"]["execution_ready"] is False
    assert plan["route_contract"]["required_tools"] == ["order_proposal_create"]
    assert plan["route_contract"]["missing_required_tools"] == ["order_proposal_create"]
    assert "order_proposal_create" not in steps
    assert L.DIRECT_BROKER_MUTATION_TOOLS.isdisjoint(steps)
    assert L.DIRECT_BROKER_MUTATION_TOOLS & registered <= set(plan["blocked_actions"])
    assert L.DIRECT_BROKER_MUTATION_TOOLS.isdisjoint(plan["allowed_tools"])
    assert "place_order" not in steps
    assert plan["blocked_actions_basis"] == "live_registered_surface"


@pytest.mark.parametrize("intent", ["buy_analysis", "profit_taking"])
def test_proposal_lane_allows_reconcile_helpers_without_sequencing(intent: str):
    plan = _plan(intent, "kr")
    allowed = set(plan["allowed_tools"])
    blocked = set(plan["blocked_actions"])
    steps = set(_step_tools(plan))

    assert L.RECONCILE_TOOLS & _ALL <= allowed
    assert (L.RECONCILE_TOOLS & _ALL).isdisjoint(blocked)
    assert L.RECONCILE_TOOLS.isdisjoint(steps)


def test_sell_fill_safety_preview_precedes_proposal():
    plan = _plan("profit_taking", "kr")
    steps = _step_tools(plan)

    assert steps[-2:] == ["sell_ladder_fill_preview", "order_proposal_create"]
    assert "sell_ladder_fill_preview" in plan["allowed_tools"]
    assert "sell_ladder_fill_preview" not in plan["blocked_actions"]


@pytest.mark.parametrize("intent", ["buy_analysis", "profit_taking"])
def test_broker_preview_is_not_an_operator_step_for_proposal_lanes(intent: str):
    plan = _plan(intent, "kr")

    assert "toss_preview_order" not in _step_tools(plan)
    assert "toss_preview_order" not in plan["allowed_tools"]
    assert "toss_preview_order" in plan["blocked_actions"]


def test_profile_intersection_drops_unregistered_discovery_tool():
    registered = _ALL - {"toss_place_order"}
    plan = _plan("discovery", "kr", registered=registered)

    assert "toss_place_order" not in _step_tools(plan)
    assert "toss_place_order" not in plan["allowed_tools"]
    assert "toss_place_order" not in plan["blocked_actions"]


_CRYPTO_MUTATION = {
    "place_order",
    "modify_order",
    "cancel_order",
    "buy_ladder_fill_preview",
    "sell_ladder_fill_preview",
    "get_order_history",
    "live_reconcile_orders",
    "kis_mock_reconciliation_run",
}
_CRYPTO_REGISTERED = set(L.READ_ONLY_ADVISORY_TOOLS) | _CRYPTO_MUTATION


def test_crypto_discovery_keeps_legacy_generic_place_order_injection():
    plan = _plan("discovery", "crypto", registered=_CRYPTO_REGISTERED)
    steps = _step_tools(plan)

    assert plan["success"] is True
    assert plan["route_contract"]["execution_mode"] == "legacy_direct"
    assert "place_order" in steps
    assert "place_order" in plan["allowed_tools"]
    assert "place_order" not in plan["blocked_actions"]
    assert "toss_place_order" not in steps


@pytest.mark.parametrize("intent", ["buy_analysis", "profit_taking"])
def test_crypto_proposal_lanes_never_restore_generic_place_order(intent: str):
    registered = _CRYPTO_REGISTERED | {"order_proposal_create"}
    plan = _plan(intent, "crypto", registered=registered)

    assert plan["success"] is True
    assert "place_order" not in _step_tools(plan)
    assert "place_order" not in plan["allowed_tools"]
    assert "place_order" in plan["blocked_actions"]


def test_hard_constraints_reference_policy_and_proposal_contract():
    buy = " ".join(_plan("buy_analysis", "kr")["hard_constraints"])
    sell = " ".join(_plan("profit_taking", "kr")["hard_constraints"])

    assert "sell.loss_guard_min_multiple" in buy
    assert "1.01" not in buy
    for joined in (buy, sell):
        assert "order_proposal_create" in joined
        assert "Telegram human approval" in joined
        assert "broker evidence" in joined
        assert "toss_place_order" not in joined
        assert "kis_live_place_order" not in joined
        assert "toss_cancel_order" not in joined


def test_day_expiry_constraint_is_broker_split_not_generic_2000():
    """#876 — both lanes must carry the measured Toss 15:30 expiry and the
    honest KIS to_confirm, never the retired generic 20:00."""

    for lane in ("buy", "sell"):
        joined = " ".join(L.HARD_CONSTRAINTS[lane])
        assert "order.day_expiry_kst" in joined
        assert "toss_live" in joined
        assert "15:30" in joined
        assert "to_confirm" in joined
        assert "20:00" not in joined


def test_buy_discovery_have_negative_class_constraint():
    for lane in ("buy", "discovery"):
        joined = " ".join(L.HARD_CONSTRAINTS[lane]).lower()
        assert "deferred_no_action" in joined
        assert "confidence" in joined
        assert "forecast" in joined
        assert "outcome_rule_version='window-touch-v1-high-gte-low-lte'" in joined


# ---------------------------------------------------------------------------
# ROB-1238: order_proposal_void lane surface
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("intent", ["buy_analysis", "profit_taking"])
def test_proposal_lanes_unblock_order_proposal_void(intent: str):
    """The lane that owns proposals must be able to retire one.

    `order_proposal_void` is in PROPOSAL_LIFECYCLE_TOOLS -> MUTATION_TOOLS but
    was in no lane's allowed set, so every lane reported it blocked and phantom
    proposals accumulated with nothing able to clear them.
    """
    plan = _plan(intent, "kr")
    allowed = set(plan["allowed_tools"])
    blocked = set(plan["blocked_actions"])
    steps = set(_step_tools(plan))

    assert "order_proposal_void" in allowed
    assert "order_proposal_void" not in blocked
    # A cleanup lever, not a workflow step: it must not enter the sequence.
    assert "order_proposal_void" not in steps


@pytest.mark.parametrize("intent", ["discovery", "market_brief"])
def test_non_proposal_lanes_keep_order_proposal_void_blocked(intent: str):
    """MUTANT cross-lane: the unblock is scoped, not a wholesale opening."""
    plan = _plan(intent, "kr")

    assert "order_proposal_void" not in set(plan["allowed_tools"])
    if "order_proposal_void" in _ALL:
        assert "order_proposal_void" in set(plan["blocked_actions"])


def test_buy_allows_reserve_net_consumer_without_sequencing_it() -> None:
    plan = _plan("buy_analysis", "kr")

    assert "support_reserve_net_consume" in set(plan["allowed_tools"])
    assert "support_reserve_net_consume" not in set(plan["blocked_actions"])
    assert "support_reserve_net_consume" not in {
        step["tool"] for step in plan["standard_tool_sequence"]
    }


@pytest.mark.parametrize("intent", ["profit_taking", "discovery", "market_brief"])
def test_non_buy_lanes_keep_reserve_net_consumer_blocked(intent: str) -> None:
    market = "kr"
    plan = _plan(intent, market)

    assert "support_reserve_net_consume" not in set(plan["allowed_tools"])
    if "support_reserve_net_consume" in _ALL:
        assert "support_reserve_net_consume" in set(plan["blocked_actions"])


# ---------------------------------------------------------------------------
# hk #678 / #828: live-session-harness-denied tools are blocked, never advertised
# ---------------------------------------------------------------------------

# Tools that were advertised in allowed_tools before #828, mapped to the
# intents whose lanes carried them.
_DENIED_PREVIOUSLY_ADVERTISED = {
    "get_upbit_altseason": [
        "buy_analysis",
        "profit_taking",
        "discovery",
        "market_brief",
    ],
    "get_intraday_investor_flow": [
        "buy_analysis",
        "profit_taking",
        "discovery",
        "market_brief",
    ],
    "decision_table_validate": [
        "buy_analysis",
        "profit_taking",
        "discovery",
        "market_brief",
    ],
    "kis_live_get_order_history": ["buy_analysis", "profit_taking"],
}


def _denied_for_market(market: str) -> frozenset[str]:
    return L.HARNESS_DENIED_TOOLS - L.HARNESS_DENIED_MARKET_RELIEF.get(
        market, frozenset()
    )


@pytest.mark.parametrize("tool", sorted(_DENIED_PREVIOUSLY_ADVERTISED))
def test_harness_denied_tool_blocked_where_previously_advertised(tool: str):
    # Q-58 / task #911: get_upbit_altseason is re-admitted on the crypto live
    # harness only; every other (tool, market) pair stays denied.
    markets = ("kr", "us") if tool == "get_upbit_altseason" else ("kr", "us", "crypto")
    for intent in _DENIED_PREVIOUSLY_ADVERTISED[tool]:
        for market in markets:
            plan = _plan(intent, market)
            assert tool not in plan["allowed_tools"], (tool, intent, market)
            assert tool in plan["blocked_actions"], (tool, intent, market)
            assert tool not in _step_tools(plan), (tool, intent, market)
            assert (
                plan["harness_denied_tools"].get(tool) == L.HARNESS_DENIED_TOOL_BASIS
            ), (tool, intent, market)
            assert plan["blocked_actions_basis"] == "live_registered_surface"


def test_crypto_market_readmits_get_upbit_altseason():
    # Q-58 / task #911: the live crypto session harness carries the tool again
    # (robin-prefect kr_live_sessions.py LIVE_ALLOWED_TOOLS), so crypto routes
    # advertise it while kr/us stay denied.
    for intent in _DENIED_PREVIOUSLY_ADVERTISED["get_upbit_altseason"]:
        plan = _plan(intent, "crypto")
        assert "get_upbit_altseason" in plan["allowed_tools"], intent
        assert "get_upbit_altseason" not in plan["blocked_actions"], intent
        assert "get_upbit_altseason" not in plan["harness_denied_tools"], intent
        assert plan["blocked_actions_basis"] == "live_registered_surface"


def test_crypto_readmission_does_not_leak_to_unregistered_or_other_markets():
    # Relief is market-scoped and still intersected with the live registry:
    # unregistered stays unadvertised, kr/us stay denied.
    registered = _ALL - {"get_upbit_altseason"}
    plan = _plan("market_brief", "crypto", registered=registered)
    assert "get_upbit_altseason" not in plan["allowed_tools"]
    for market in ("kr", "us"):
        plan = _plan("market_brief", market)
        assert "get_upbit_altseason" not in plan["allowed_tools"]
        assert "get_upbit_altseason" in plan["blocked_actions"]


@pytest.mark.parametrize("intent", ["buy_analysis", "profit_taking"])
@pytest.mark.parametrize("market", ["kr", "us", "crypto"])
def test_kis_order_history_removed_but_toss_helper_survives(intent, market):
    plan = _plan(intent, market)

    assert "kis_live_get_order_history" not in plan["allowed_tools"]
    assert "kis_live_get_order_history" in plan["blocked_actions"]
    # ROB-660/666 lane grant: only the harness-denied KIS variant was removed.
    assert "toss_get_order_history" in plan["allowed_tools"]
    assert "toss_get_order_history" not in plan["blocked_actions"]


@pytest.mark.parametrize("intent", ["discovery", "market_brief"])
@pytest.mark.parametrize("market", ["kr", "us", "crypto"])
def test_kis_order_history_stays_blocked_in_lanes_that_never_had_it(intent, market):
    # Never advertised here; removing the buy/sell lane grant must not spill.
    plan = _plan(intent, market)
    assert "kis_live_get_order_history" not in plan["allowed_tools"]
    assert "kis_live_get_order_history" in plan["blocked_actions"]


@pytest.mark.parametrize("intent", ["buy_analysis", "profit_taking"])
@pytest.mark.parametrize("market", ["kr", "us", "crypto"])
def test_denied_tools_blocked_on_proposal_led_lanes(intent, market):
    plan = _plan(intent, market)
    denied_in_lane = _denied_for_market(market) & _ALL

    assert denied_in_lane.isdisjoint(plan["allowed_tools"])
    assert denied_in_lane <= set(plan["blocked_actions"])
    assert denied_in_lane.isdisjoint(_step_tools(plan))


def test_buy_sequence_drops_denied_foreign_flow_gate_step():
    # The playbook buy lane still defines the recovery-gate step, but the
    # emitted plan must not instruct a call the harness will deny.
    assert "get_intraday_investor_flow" in L.ordered_lane_tool_names("buy")
    for market in ("kr", "us", "crypto"):
        plan = _plan("buy_analysis", market)
        assert "get_intraday_investor_flow" not in _step_tools(plan)


def test_denied_tools_blocked_on_account_cleanup_route():
    for market in sorted(L.ACCOUNT_CLEANUP_MARKETS):
        plan = _plan("profit_taking", market, purpose=L.ACCOUNT_CLEANUP_PURPOSE)
        for tool in _denied_for_market(market):
            assert tool not in plan["allowed_tools"], (tool, market)
            assert tool in plan["blocked_actions"], (tool, market)
            assert tool not in _step_tools(plan), (tool, market)
            assert (
                plan["harness_denied_tools"].get(tool) == L.HARNESS_DENIED_TOOL_BASIS
            ), (tool, market)
        if market == "crypto":
            # Q-58 relief reaches the cleanup route too.
            assert "get_upbit_altseason" in plan["allowed_tools"]
            assert "get_upbit_altseason" not in plan["harness_denied_tools"]


@pytest.mark.parametrize("intent", sorted(L.INTENT_TO_LANE))
@pytest.mark.parametrize("market", ["kr", "us", "crypto"])
def test_no_other_tool_lost_its_advertisement(intent, market):
    plan = _plan(intent, market)
    allowed = set(plan["allowed_tools"])

    assert allowed.isdisjoint(_denied_for_market(market))
    # Every surviving read-only advisory tool is still advertised: the delta is
    # exactly the four denied tools, nothing else.
    assert (L.READ_ONLY_ADVISORY_TOOLS & _ALL) <= allowed


def test_lifecycle_allowance_expands_only_through_expire_sweep():
    """The separate re-dispatch lifecycle helper stays blocked everywhere.

    `order_proposal_expire_sweep` and `order_proposal_redispatch` were not part
    of the ROB-1238 incident; widening this map is a deliberate act, not a
    side effect of the void fix.
    """
    granted = set().union(*L.LANE_PROPOSAL_LIFECYCLE_ALLOWED.values())
    assert granted == {"order_proposal_void", "order_proposal_expire_sweep"}
    assert granted <= L.PROPOSAL_LIFECYCLE_TOOLS
    assert set(L.LANE_PROPOSAL_LIFECYCLE_ALLOWED) == set(L.PROPOSAL_LED_LANES)
    for intent in ("discovery", "market_brief"):
        plan = _plan(intent, "kr")
        assert (L.PROPOSAL_LIFECYCLE_TOOLS & _ALL).isdisjoint(plan["allowed_tools"])


# --- hk 1040 (operator 10-16 dr-1040-1 A): toss_get_orderable_cash on kr/us ---

_ORDERABLE_CASH = "toss_get_orderable_cash"
_ALL_INTENTS = tuple(L.INTENT_TO_LANE)


@pytest.mark.parametrize("intent", _ALL_INTENTS)
@pytest.mark.parametrize("market", ["kr", "us"])
def test_1040_kr_us_routes_allow_toss_get_orderable_cash(intent, market):
    """The KR/US live harness carries the tool (robin-prefect
    LIVE_KR_US_ONLY_TOOLS), so every kr/us lane advertises it as allowed and
    no longer lists it in blocked_actions — a compliant session may call it.
    It is a helper, not a workflow step."""
    plan = _plan(intent, market)
    assert _ORDERABLE_CASH in plan["allowed_tools"]
    assert _ORDERABLE_CASH not in plan["blocked_actions"]
    assert _ORDERABLE_CASH not in _step_tools(plan)
    assert _ORDERABLE_CASH not in plan["harness_denied_tools"]


@pytest.mark.parametrize("intent", _ALL_INTENTS)
def test_1040_crypto_routes_keep_blocking_toss_get_orderable_cash(intent):
    plan = _plan(intent, "crypto")
    assert _ORDERABLE_CASH not in plan["allowed_tools"]
    assert _ORDERABLE_CASH in plan["blocked_actions"]


@pytest.mark.parametrize("market", ["kr", "us"])
def test_1040_supplement_is_intersected_with_the_registry(market):
    # A surface that does not register the tool (live-kr/live-us dedicated
    # profiles) must not advertise it.
    plan = _plan("market_brief", market, registered=_ALL - {_ORDERABLE_CASH})
    assert _ORDERABLE_CASH not in plan["allowed_tools"]
    assert _ORDERABLE_CASH not in plan["blocked_actions"]


def test_1040_us_account_cleanup_route_allows_toss_get_orderable_cash():
    us = _plan("profit_taking", "us", purpose=L.ACCOUNT_CLEANUP_PURPOSE)
    assert _ORDERABLE_CASH in us["allowed_tools"]
    assert _ORDERABLE_CASH not in us["blocked_actions"]
    crypto = _plan("profit_taking", "crypto", purpose=L.ACCOUNT_CLEANUP_PURPOSE)
    assert _ORDERABLE_CASH not in crypto["allowed_tools"]
    assert _ORDERABLE_CASH in crypto["blocked_actions"]


@pytest.mark.parametrize("intent", _ALL_INTENTS)
@pytest.mark.parametrize("market", ["kr", "us", "crypto"])
def test_1040_moves_exactly_one_tool_and_nothing_else(intent, market):
    """Against the same plan built without the supplement, the only change is
    toss_get_orderable_cash moving from blocked_actions to allowed_tools on
    kr/us; every other field is identical and crypto is unchanged."""
    import copy

    after = _plan(intent, market)
    saved = copy.deepcopy(L.MARKET_EXTRA_ALLOWED)
    try:
        L.MARKET_EXTRA_ALLOWED.clear()
        before = _plan(intent, market)
    finally:
        L.MARKET_EXTRA_ALLOWED.update(saved)
    if market == "crypto":
        assert after == before
        return
    assert _ORDERABLE_CASH in before["blocked_actions"]
    assert _ORDERABLE_CASH not in before["allowed_tools"]
    assert set(after["allowed_tools"]) - set(before["allowed_tools"]) == {
        _ORDERABLE_CASH
    }
    assert set(before["allowed_tools"]) <= set(after["allowed_tools"])
    assert set(before["blocked_actions"]) - set(after["blocked_actions"]) == {
        _ORDERABLE_CASH
    }
    assert set(after["blocked_actions"]) <= set(before["blocked_actions"])
    rest = ("allowed_tools", "blocked_actions")
    assert {k: v for k, v in after.items() if k not in rest} == {
        k: v for k, v in before.items() if k not in rest
    }
