from __future__ import annotations

import json
import random
import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.core.config import Settings
from app.services.mandate.proposal_gate import proposal_account_allowed
from app.services.order_proposals import OrderProposalsService, mandate_send
from app.services.order_proposals.auto_approve import (
    AutoApproveLimits,
    auto_veto_thesis_summary,
    build_auto_approved_message,
    evaluate_auto_approve_eligibility,
    find_approval_required_tag_matches,
    find_approval_required_tags,
    limits_for_market,
)
from app.services.order_proposals.auto_approve_audit import (
    _MAX_PRICE_CONTEXT_MESSAGE_LEN,
    append_auto_approve_rejection_attempt,
    project_auto_approve_cap_observations,
    project_auto_approve_rejections,
)
from app.services.order_proposals.dispatch import (
    _unrecorded_revalidation_fallbacks,
)
from app.services.order_proposals.dispatch_contract import (
    ApprovalCardKind,
    build_proposal_dispatch_binding,
)
from app.services.order_proposals.revalidation import (
    RungOutcome,
    _apply_eligibility_gate,
    revalidate_and_submit,
)
from app.services.order_proposals.service import RungInput
from app.services.order_proposals.telegram_callback import _handle_approve


def _group(**overrides):
    values = {
        "market": "equity_kr",
        "account_mode": "kis_live",
        "broker_account_id": "acct-1",
        "order_type": "limit",
        "action": "place",
        "exit_intent": None,
        "thesis": "test thesis",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _rung(**overrides):
    values = {
        "rung_index": 0,
        "side": "buy",
        "limit_price": Decimal("97000"),
        "quantity": Decimal("2"),
        "notional": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


_LIMITS = AutoApproveLimits(
    min_distance_pct=Decimal("3"),
    per_order_cap=Decimal("200000"),
    daily_cap=Decimal("500000"),
    policy_version="test-policy",
)


def test_limits_policy_content_hash_preserves_legacy_positional_order():
    limits = AutoApproveLimits(
        Decimal("3"),
        Decimal("200000"),
        Decimal("500000"),
        "test-policy",
        "expanded",
        Decimal("1"),
        Decimal("200"),
    )

    assert limits.mode == "expanded"
    assert limits.round_trip_cost_bps == Decimal("200")
    assert limits.policy_content_hash is None


def test_buy_at_distance_and_daily_cap_boundary_is_eligible():
    decision = evaluate_auto_approve_eligibility(
        group=_group(),
        rung=_rung(),
        preview={"success": True, "current_price": "100000"},
        limits=_LIMITS,
        daily_notional=Decimal("306000"),
    )

    assert decision.eligible is True
    assert decision.reason == "eligible"
    assert decision.details["policy_version"] == "test-policy"
    assert decision.details["daily_notional_after"] == "500000"


def test_sell_requires_distance_and_previewed_loss_guard():
    eligible = evaluate_auto_approve_eligibility(
        group=_group(),
        rung=_rung(side="sell", limit_price=Decimal("103000"), quantity=Decimal("1")),
        preview={"success": True, "current_price": "100000"},
        limits=_LIMITS,
        daily_notional=Decimal("0"),
    )
    blocked = evaluate_auto_approve_eligibility(
        group=_group(),
        rung=_rung(side="sell", limit_price=Decimal("103000"), quantity=Decimal("1")),
        preview={
            "success": False,
            "current_price": "100000",
            "error": "sell price below average purchase price floor",
        },
        limits=_LIMITS,
        daily_notional=Decimal("0"),
    )

    assert eligible.eligible is True
    assert eligible.details["loss_guard"] == "preview_passed"
    assert blocked.eligible is False
    assert blocked.reason == "preview_guard_failed"


@pytest.mark.parametrize(
    ("group_overrides", "rung_overrides", "expected_reason"),
    [
        ({"order_type": "market"}, {}, "order_type_not_limit"),
        # §141차: `replace`/`cancel` are no longer categorically excluded, so
        # the only action that still fails on the action itself is one outside
        # the supported vocabulary -- and it fails closed, not open.
        ({"action": "amend"}, {}, "action_not_supported"),
        ({"action": None}, {}, None),  # NULL action means `place`
        # A cancel/replace whose target evidence never made it onto the group
        # cannot prove the order is this account's to touch.
        ({"action": "replace"}, {}, "target_evidence_missing"),
        ({"action": "cancel"}, {}, "target_evidence_missing"),
        ({"exit_intent": "loss_cut"}, {"side": "sell"}, "loss_cut_intent"),
        (
            {"exit_intent": "unknown_future_intent"},
            {"side": "sell"},
            "exit_intent_present",
        ),
        ({"account_mode": "toss_live"}, {}, "account_not_veto_capable"),
        ({}, {"limit_price": Decimal("98000")}, "distance_below_minimum"),
        ({}, {"quantity": Decimal("3")}, "per_order_cap_exceeded"),
    ],
)
def test_ineligible_orders_fail_closed(
    group_overrides, rung_overrides, expected_reason
):
    decision = evaluate_auto_approve_eligibility(
        group=_group(**group_overrides),
        rung=_rung(**rung_overrides),
        preview={"success": True, "current_price": "100000"},
        limits=_LIMITS,
        daily_notional=Decimal("0"),
    )

    if expected_reason is None:
        assert decision.eligible is True
        assert decision.details["action"] == "place"
        return
    assert decision.eligible is False
    assert decision.reason == expected_reason


def test_daily_cap_one_unit_over_boundary_is_ineligible():
    decision = evaluate_auto_approve_eligibility(
        group=_group(),
        rung=_rung(),
        preview={"success": True, "current_price": "100000"},
        limits=_LIMITS,
        daily_notional=Decimal("306001"),
    )

    assert decision.eligible is False
    assert decision.reason == "daily_cap_exceeded"


# ---------------------------------------------------------------------------
# AUTO-APPROVE-EXPAND (§40차) — expanded-mode classification
# ---------------------------------------------------------------------------

# Cost rate deliberately 200bps so the "net P&L exactly zero" boundary lands on
# round numbers: net == 0 <=> limit * (1 - 0.02) == avg_buy_price.
_EXPANDED = AutoApproveLimits(
    min_distance_pct=Decimal("3"),
    per_order_cap=Decimal("200000"),
    daily_cap=Decimal("500000"),
    policy_version="test-policy",
    mode="expanded",
    breakeven_band_pct=Decimal("1"),
    round_trip_cost_bps=Decimal("200"),
)


def _evaluate(
    *, limits=_EXPANDED, group_overrides=None, preview=None, **rung_overrides
):
    return evaluate_auto_approve_eligibility(
        group=_group(**(group_overrides or {})),
        rung=_rung(**rung_overrides),
        preview=preview if preview is not None else {"success": True},
        limits=limits,
        daily_notional=Decimal("0"),
    )


def _sell_preview(*, current_price="100000", avg_buy_price="98000", **extra):
    preview = {
        "success": True,
        "current_price": current_price,
        "avg_buy_price": avg_buy_price,
    }
    preview.update(extra)
    return preview


def test_expanded_buy_inside_min_distance_is_eligible():
    """§40차 ① — a buy no longer has to rest 3% away, only below the market."""
    decision = _evaluate(
        limit_price=Decimal("99500"),
        quantity=Decimal("1"),
        preview={"success": True, "current_price": "100000"},
    )

    assert decision.eligible is True
    assert decision.details["mode"] == "expanded"


def test_i23_mandate_buy_below_market_requires_human_approval():
    decision = _evaluate(
        group_overrides={"mandate_plan_id": 42},
        limit_price=Decimal("99500"),
        quantity=Decimal("1"),
        preview={"success": True, "current_price": "100000"},
    )

    assert decision.eligible is False
    assert decision.reason == "mandate_not_eligible"


def test_mandate_proposal_accounts_default_closed_and_only_kiwoom_mock_is_accepted():
    default = Settings.model_fields["MANDATE_PLAN_PROPOSAL_ACCOUNT_MODES"].default
    assert default == ""
    assert not proposal_account_allowed("kiwoom_mock", default)
    configured = "kiwoom_mock,kiwoom_mock_us,kis_live,toss_live"
    assert proposal_account_allowed("kiwoom_mock", configured)
    # hk 5651 T4c opens no live account (typed send evidence and quote provenance for
    # KIS and Toss are follow-up hk 5696), listed or not
    for mode in ("kis_live", "toss_live", "kiwoom_mock_us", "upbit"):
        assert not proposal_account_allowed(mode, configured)


@pytest.mark.asyncio
async def test_i23_mandate_auto_revalidation_blocks_before_broker(monkeypatch):
    group = _group(
        mandate_plan_id=42,
        account_mode="kiwoom_mock",
        source_asof={},
        superseded_by_proposal_id=None,
        lifecycle_state="proposed",
    )
    rung = _rung(state="pending_approval")
    service = AsyncMock()
    service.get_proposal.return_value = (group, [rung])
    broker = AsyncMock(side_effect=AssertionError("unexpected broker call"))
    eligible = AsyncMock(side_effect=AssertionError("unexpected eligibility gate"))
    monkeypatch.setattr(
        "app.services.order_proposals.revalidation.evaluate_approval_window_boundary",
        AsyncMock(return_value=SimpleNamespace(allowed=True)),
    )

    async def broker_path(**kwargs):
        return await kwargs["place_order_fn"]()

    monkeypatch.setattr(
        "app.services.order_proposals.revalidation._revalidate_place_rung",
        broker_path,
    )

    outcomes = await revalidate_and_submit(
        service=service,
        proposal_id=uuid.uuid4(),
        now=datetime.now(UTC),
        place_order_fn=broker,
        eligibility_gate=eligible,
        expected_policy_stamp="fixture",
    )

    # T4c: the automatic path stays closed until T5 (no switch, no D2 release):
    # the rung falls back to a person and nothing reaches the broker or the gate.
    assert outcomes == [
        RungOutcome(
            rung.rung_index,
            "approval_required",
            {"reason": "mandate_switch_off"},
        )
    ]
    broker.assert_not_called()
    eligible.assert_not_called()
    service.transition_rung.assert_not_called()
    assert rung.state == "pending_approval"


@pytest.mark.asyncio
async def test_i23_mandate_telegram_approve_blocks_before_nonce_or_submit(monkeypatch):
    group = _group(
        mandate_plan_id=42,
        mandate_tranche_index=1,
        proposal_id=uuid.uuid4(),
        account_mode="kiwoom_mock",
    )
    rung = _rung(state="pending_approval")
    service = AsyncMock()
    service.get_proposal.return_value = (group, [rung])
    service.acquire_commit_lease.return_value = True
    now = datetime.now(UTC)
    monkeypatch.setattr(
        "app.services.order_proposals.telegram_callback._preflight_proposal_callback",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        "app.services.order_proposals.telegram_callback._evaluate_bound_window",
        AsyncMock(return_value=SimpleNamespace(allowed=True, observed_at=now)),
    )
    submit = AsyncMock(side_effect=AssertionError("unexpected submit call"))
    proposal_id = uuid.uuid4()
    # T4c: the callback asks the send boundary before the nonce; a refusal leaves
    # the nonce, the lease and the rung untouched.
    monkeypatch.setattr(
        mandate_send.DEFAULT_PORT,
        "boundary_refusal",
        AsyncMock(return_value="mandate_plan_not_active"),
    )
    monkeypatch.setattr(
        mandate_send.settings, "MANDATE_APPROVER_TELEGRAM_USER_IDS", "1"
    )
    monkeypatch.setattr(
        mandate_send.DEFAULT_PORT,
        "account_ref_resolver",
        AsyncMock(return_value="acct-ref"),
    )

    result = await _handle_approve(
        session=AsyncMock(),
        service=service,
        proposal_id=proposal_id,
        callback=SimpleNamespace(),
        now=now,
        notifier=AsyncMock(),
        chat_id="1",
        message_id=None,
        callback_query_id=None,
        telegram_user_id="1",
        revalidate_fn=submit,
    )

    assert result == {
        "handled": False,
        "reason": "mandate_plan_not_active",
        "proposal_id": str(proposal_id),
    }
    submit.assert_not_called()
    service.consume_published_proposal_callback.assert_not_called()
    service.acquire_commit_lease.assert_not_called()
    service.transition_rung.assert_not_called()
    assert rung.state == "pending_approval"


def test_off_mode_rejects_what_expanded_would_allow():
    """Mutant ⑧ — the §40차 rules must not leak into the default mode."""
    near_market_buy = {
        "limit_price": Decimal("99500"),
        "quantity": Decimal("1"),
        "preview": {"success": True, "current_price": "100000"},
    }
    profitable_near_market_sell = {
        "side": "sell",
        "limit_price": Decimal("100500"),
        "quantity": Decimal("1"),
        "preview": _sell_preview(),
    }

    for kwargs in (near_market_buy, profitable_near_market_sell):
        off = _evaluate(limits=_LIMITS, **kwargs)
        expanded = _evaluate(**kwargs)

        assert off.eligible is False
        assert off.reason == "distance_below_minimum"
        assert expanded.eligible is True


def test_s156_marketable_take_profit_sell_is_the_only_post_hoc_veto_exception():
    """A marketable limit sell may pass only after fee-netted profit proof."""
    buy = _evaluate(
        limit_price=Decimal("100001"),
        quantity=Decimal("1"),
        preview={"success": True, "current_price": "100000"},
    )
    sell = _evaluate(
        side="sell",
        limit_price=Decimal("100000"),
        quantity=Decimal("1"),
        preview=_sell_preview(avg_buy_price="90000"),
    )

    assert (buy.eligible, buy.reason) == (False, "marketable_not_resting")
    assert (sell.eligible, sell.reason) == (True, "eligible")
    assert sell.details["marketability"] == "marketable_profit_take"
    assert sell.details["loss_guard"] == "net_profit_proven"


def test_s156_marketable_profit_sell_does_not_use_tier_metadata():
    """The objective profit predicate, not self-described tier metadata, clears it."""
    common = {
        "side": "sell",
        "limit_price": Decimal("100000"),
        "quantity": Decimal("1"),
        "preview": _sell_preview(avg_buy_price="90000"),
    }
    plain = _evaluate(**common)
    decorated = _evaluate(
        group_overrides={"rationale": {"tier": "profit_ladder"}, "strategy": "tier-1"},
        **common,
    )

    assert (plain.eligible, plain.reason) == (True, "eligible")
    assert (decorated.eligible, decorated.reason) == (True, "eligible")
    assert decorated.details["marketability"] == "marketable_profit_take"


def test_s156_marketable_buy_and_nonprofit_sells_remain_manual():
    """MUTATION-ANCHOR: s156-marketable-profit-gate."""
    buy = _evaluate(
        limit_price=Decimal("100000"),
        quantity=Decimal("1"),
        preview={"success": True, "current_price": "100000"},
    )
    loss = _evaluate(
        side="sell",
        limit_price=Decimal("100000"),
        quantity=Decimal("1"),
        preview=_sell_preview(avg_buy_price="110000"),
    )
    breakeven = _evaluate(
        side="sell",
        limit_price=Decimal("100000"),
        quantity=Decimal("1"),
        preview=_sell_preview(avg_buy_price="100000"),
    )
    unclassifiable = _evaluate(
        side="sell",
        limit_price=Decimal("100000"),
        quantity=Decimal("1"),
        preview=_sell_preview(avg_buy_price=None),
    )

    assert (buy.eligible, buy.reason) == (False, "marketable_not_resting")
    assert (loss.eligible, loss.reason) == (
        False,
        "expected_pnl_not_positive",
    ), "MUTATION-ANCHOR: s156-marketable-profit-gate"
    assert (breakeven.eligible, breakeven.reason) == (False, "breakeven_band")
    assert (unclassifiable.eligible, unclassifiable.reason) == (
        False,
        "sell_classification_unavailable",
    ), "MUTATION-ANCHOR: s156-marketable-profit-gate"


def test_s156_off_mode_keeps_rob871_marketability_even_for_proven_profit():
    """The objective exception is subordinate to the default-off expanded mode."""
    decision = _evaluate(
        limits=_LIMITS,
        side="sell",
        limit_price=Decimal("100000"),
        quantity=Decimal("1"),
        preview=_sell_preview(avg_buy_price="90000"),
    )

    assert (decision.eligible, decision.reason) == (False, "distance_below_minimum")


def test_expanded_limit_exactly_on_the_market_is_marketable():
    """A limit priced ON the market can fill before the card is seen."""
    buy = _evaluate(
        limit_price=Decimal("100000"),
        quantity=Decimal("1"),
        preview={"success": True, "current_price": "100000"},
    )
    sell = _evaluate(
        side="sell",
        limit_price=Decimal("100000"),
        quantity=Decimal("1"),
        preview=_sell_preview(),
    )

    assert (buy.eligible, buy.reason) == (False, "marketable_not_resting")
    # Here gross P&L exactly equals the full round-trip charge, so the
    # marketable sell cannot use §156's net-profit exception.
    assert (sell.eligible, sell.reason) == (False, "expected_pnl_not_positive")


def test_s156_limit_equal_to_avg_buy_price_is_rejected_as_breakeven_band():
    """The textual `limit >= avg` predicate does not waive fee/band safety."""
    decision = _evaluate(
        side="sell",
        limit_price=Decimal("100000"),
        quantity=Decimal("1"),
        preview=_sell_preview(current_price="100000", avg_buy_price="100000"),
    )

    assert (decision.eligible, decision.reason) == (False, "breakeven_band")


def test_s156_marketable_sell_just_outside_band_with_nonpositive_net_is_rejected():
    """MUTATION-ANCHOR: s156-marketable-profit-gate."""
    # 101001 is just outside the inclusive +1% band around 100000, but the
    # 200bp round-trip charge is larger than the 1001 gross gain.
    decision = _evaluate(
        side="sell",
        limit_price=Decimal("101001"),
        quantity=Decimal("1"),
        preview=_sell_preview(current_price="101001", avg_buy_price="100000"),
    )

    assert decision.details["net_pnl"] == "-1019.02"
    assert (decision.eligible, decision.reason) == (
        False,
        "expected_pnl_not_positive",
    ), "MUTATION-ANCHOR: s156-marketable-profit-gate"


def test_s156_marketable_profit_sell_still_obeys_per_order_and_daily_caps():
    per_order = _evaluate(
        side="sell",
        limit_price=Decimal("100000"),
        quantity=Decimal("3"),
        preview=_sell_preview(avg_buy_price="90000"),
    )
    daily = evaluate_auto_approve_eligibility(
        group=_group(),
        rung=_rung(side="sell", limit_price=Decimal("100000"), quantity=Decimal("1")),
        preview=_sell_preview(avg_buy_price="90000"),
        limits=_EXPANDED,
        daily_notional=Decimal("400001"),
    )

    assert (per_order.eligible, per_order.reason) == (False, "per_order_cap_exceeded")
    assert (daily.eligible, daily.reason) == (False, "daily_cap_exceeded")


def test_s156_marketable_profit_sell_caps_use_execution_price(monkeypatch):
    """C14: a deeply discounted marketable sell cannot understate either cap."""
    from app.services.order_proposals import auto_approve as module

    monkeypatch.setattr(module.settings, "ORDER_PROPOSALS_TOSS_LIVE_VETO_ENABLED", True)
    caps = AutoApproveLimits(
        min_distance_pct=Decimal("3"),
        per_order_cap=Decimal("2000000"),
        daily_cap=Decimal("2500000"),
        policy_version="test-policy",
        mode="expanded",
        breakeven_band_pct=Decimal("1"),
        round_trip_cost_bps=Decimal("200"),
    )
    group = {"account_mode": "toss_live", "market": "equity_kr"}

    # C14 form: booked limit notional is only 1.9M, but a fresh 1,000 KRW
    # market makes the executable amount 19M.  It must fail the 2M order cap.
    per_order = _evaluate(
        limits=caps,
        group_overrides=group,
        side="sell",
        limit_price=Decimal("100"),
        quantity=Decimal("19000"),
        preview=_sell_preview(current_price="1000", avg_buy_price="1"),
    )
    assert (per_order.eligible, per_order.reason) == (
        False,
        "per_order_cap_exceeded",
    )
    assert per_order.details["notional"] == "19000000"

    # Per-order cap can pass exactly while the same execution-price measure
    # still trips the daily circuit breaker.  Booked 1M + 600k would pass;
    # executable 2M + 600k must not.
    daily = evaluate_auto_approve_eligibility(
        group=_group(**group),
        rung=_rung(side="sell", limit_price=Decimal("100"), quantity=Decimal("10000")),
        preview=_sell_preview(current_price="200", avg_buy_price="1"),
        limits=caps,
        daily_notional=Decimal("600000"),
    )
    assert (daily.eligible, daily.reason) == (False, "daily_cap_exceeded")
    assert daily.details["daily_notional_after"] == "2600000"

    # A normal marketable take-profit at the exact execution-price boundary is
    # still eligible; this is a cap-basis repair, not a sell-loss guard change.
    normal = _evaluate(
        limits=caps,
        group_overrides=group,
        side="sell",
        limit_price=Decimal("199"),
        quantity=Decimal("10000"),
        preview=_sell_preview(current_price="200", avg_buy_price="1"),
    )
    assert (normal.eligible, normal.reason) == (True, "eligible")
    assert normal.details["notional"] == "2000000"
    assert normal.details["daily_notional_after"] == "2000000"


def test_s156_execution_price_cap_basis_leaves_other_rungs_unchanged():
    """Resting sells, buys, and `off` keep their booked-limit cap measure."""
    expanded = AutoApproveLimits(
        min_distance_pct=Decimal("3"),
        per_order_cap=Decimal("2000000"),
        daily_cap=Decimal("5000000"),
        policy_version="test-policy",
        mode="expanded",
        breakeven_band_pct=Decimal("1"),
        round_trip_cost_bps=Decimal("200"),
    )
    off = replace(expanded, mode="off")
    cases = (
        (
            _evaluate(
                limits=expanded,
                side="sell",
                limit_price=Decimal("201"),
                quantity=Decimal("9000"),
                preview=_sell_preview(current_price="200", avg_buy_price="1"),
            ),
            "1809000",
        ),
        (
            _evaluate(
                limits=expanded,
                side="buy",
                limit_price=Decimal("199"),
                quantity=Decimal("9000"),
                preview={"success": True, "current_price": "200"},
            ),
            "1791000",
        ),
        (
            _evaluate(
                limits=off,
                side="sell",
                limit_price=Decimal("206"),
                quantity=Decimal("9000"),
                preview={"success": True, "current_price": "200"},
            ),
            "1854000",
        ),
    )

    for decision, booked_notional in cases:
        assert (decision.eligible, decision.reason) == (True, "eligible")
        assert decision.details["notional"] == booked_notional
        assert decision.details["daily_notional_after"] == booked_notional


def test_off_mode_keeps_its_non_strict_distance_boundary():
    """ROB-871 boundary unchanged: exactly min_distance_pct away stays eligible."""
    buy = _evaluate(
        limits=_LIMITS,
        limit_price=Decimal("97000"),
        quantity=Decimal("1"),
        preview={"success": True, "current_price": "100000"},
    )
    sell = _evaluate(
        limits=_LIMITS,
        side="sell",
        limit_price=Decimal("103000"),
        quantity=Decimal("1"),
        preview={"success": True, "current_price": "100000"},
    )

    assert buy.eligible is True
    assert sell.eligible is True


def test_expanded_take_profit_sell_is_eligible():
    """§40차 ② — profit proven at the limit price, net of round-trip cost."""
    decision = _evaluate(
        side="sell",
        limit_price=Decimal("105000"),
        quantity=Decimal("1"),
        preview=_sell_preview(),
    )

    assert decision.eligible is True
    assert decision.details["loss_guard"] == "net_profit_proven"
    # gross 7000 - 105000 * 2% = 4900
    assert decision.details["gross_pnl"] == "7000"
    assert decision.details["round_trip_cost"] == "2100"
    assert decision.details["net_pnl"] == "4900"


def test_expanded_loss_cut_intent_never_auto_submits():
    """Mutant ① — the highest-priority leak."""
    decision = _evaluate(
        group_overrides={"exit_intent": "loss_cut"},
        side="sell",
        limit_price=Decimal("105000"),
        quantity=Decimal("1"),
        preview=_sell_preview(),
    )

    assert decision.eligible is False
    assert decision.reason == "loss_cut_intent"


def test_expanded_sell_below_cost_is_not_auto_approved():
    """Mutant ② — negative expected P&L, even with a passing preview."""
    decision = _evaluate(
        side="sell",
        limit_price=Decimal("105000"),
        quantity=Decimal("1"),
        preview=_sell_preview(avg_buy_price="110000"),
    )

    assert decision.eligible is False
    assert decision.reason == "expected_pnl_not_positive"


def test_expanded_net_pnl_exactly_zero_requires_approval():
    """Mutant ③ — "> 0" excludes 0. 100000 * (1 - 2%) == 98000."""
    at_zero = _evaluate(
        side="sell",
        limit_price=Decimal("100000"),
        quantity=Decimal("1"),
        preview=_sell_preview(current_price="99000"),
    )
    one_tick_above = _evaluate(
        side="sell",
        limit_price=Decimal("100001"),
        quantity=Decimal("1"),
        preview=_sell_preview(current_price="99000"),
    )

    assert at_zero.details["net_pnl"] == "0"
    assert at_zero.eligible is False
    assert at_zero.reason == "expected_pnl_not_positive"
    assert one_tick_above.eligible is True


def test_expanded_fee_rate_is_charged_before_the_sign_test():
    """A gross-positive sell that round-trip cost drags to <= 0 is not a profit."""
    gross_only = (Decimal("100000") - Decimal("98000")) * Decimal("1")
    decision = _evaluate(
        side="sell",
        limit_price=Decimal("100000"),
        quantity=Decimal("1"),
        preview=_sell_preview(current_price="99000"),
    )

    assert gross_only > 0
    assert Decimal(decision.details["round_trip_cost"]) >= gross_only
    assert decision.eligible is False


def test_expanded_trusts_the_more_pessimistic_preview_pnl():
    decision = _evaluate(
        side="sell",
        limit_price=Decimal("105000"),
        quantity=Decimal("1"),
        preview=_sell_preview(realized_pnl="1000"),
    )

    assert decision.details["gross_pnl"] == "1000"
    assert decision.eligible is False
    assert decision.reason == "expected_pnl_not_positive"


@pytest.mark.parametrize(
    ("limit_price", "current_price", "avg_buy_price"),
    [
        # +1% exactly above avg cost — the avg*1.01 guard's own boundary.
        (Decimal("101000"), Decimal("100000"), "100000"),
        # -1% exactly below avg cost, still resting above the market.
        (Decimal("99000"), Decimal("98000"), "100000"),
    ],
)
def test_expanded_breakeven_band_requires_approval(
    limit_price, current_price, avg_buy_price
):
    """Mutant ④ — ±1% around cost is a human's call whatever the P&L sign."""
    decision = _evaluate(
        side="sell",
        limit_price=limit_price,
        quantity=Decimal("1"),
        preview=_sell_preview(current_price=current_price, avg_buy_price=avg_buy_price),
    )

    assert decision.eligible is False
    assert decision.reason == "breakeven_band"


@pytest.mark.parametrize("mode_limits", [_LIMITS, _EXPANDED])
@pytest.mark.parametrize(
    ("case", "group_overrides"),
    [
        ("json_key", {"rationale": {"policy_deviation": True}}),
        ("json_value", {"rationale": {"reason": "policy_deviation"}}),
        ("list", {"rationale": {"tags": ["policy_deviation"]}}),
        (
            "nested",
            {"rationale": {"context": {"decision": {"flags": ["policy_deviation"]}}}},
        ),
        ("mixed_case", {"exit_reason": "reviewed under Policy_Deviation waiver"}),
        ("source_asof", {"source_asof": {"policy_deviation": True}}),
        ("other_field", {"lot_context": {"notes": ["policy_deviation"]}}),
        ("strategy_field", {"strategy": "policy_deviation"}),
        ("void_reason_field", {"void_reason": "policy_deviation"}),
    ],
)
def test_policy_deviation_requires_approval_in_every_form_and_mode(
    mode_limits, case, group_overrides
):
    """§156 mutant: shape, case-folding, and metadata fields stay blocked."""
    decision = _evaluate(
        limits=mode_limits,
        group_overrides=group_overrides,
        limit_price=Decimal("97000"),
        quantity=Decimal("1"),
        preview={"success": True, "current_price": "100000"},
    )

    assert decision.eligible is False
    assert decision.reason == "approval_required_tag"
    assert find_approval_required_tags(_group(**group_overrides)) == (
        "policy_deviation",
    ), case


@pytest.mark.parametrize("mode_limits", [_LIMITS, _EXPANDED])
def test_table_disagreement_is_auditable_but_not_an_approval_blocker(mode_limits):
    """§156: the reported JSON-key false positive no longer demotes a rung."""
    group = _group(rationale={"table_disagreement": {"source": "operator comparison"}})

    decision = evaluate_auto_approve_eligibility(
        group=group,
        rung=_rung(limit_price=Decimal("97000"), quantity=Decimal("1")),
        preview={"success": True, "current_price": "100000"},
        limits=mode_limits,
        daily_notional=Decimal("0"),
    )

    assert find_approval_required_tags(group) == ()
    assert (decision.eligible, decision.reason) == (True, "eligible")


def test_table_disagreement_audit_projection_is_preserved_after_s156():
    """The audit allowlist is retention, not an authorization vocabulary."""
    source_asof = append_auto_approve_rejection_attempt(
        {},
        decisions=[
            {
                "rung_index": 0,
                "eligible": False,
                "reason": "approval_required_tag",
                "policy_version": "2026-08-24.2",
                "tags": "table_disagreement",
                "tag_matches": [
                    {
                        "token": "table_disagreement",
                        "field": "rationale",
                        "path": "$[24]",
                        "kind": "json_key",
                        "char_start": 0,
                    }
                ],
            }
        ],
        now=datetime(2026, 8, 26, 0, 0, tzinfo=UTC),
    )

    projected = project_auto_approve_rejections(source_asof)

    inputs = projected[0]["rungs"][0]["inputs"]
    assert inputs.get("tags") == ["table_disagreement"]
    assert inputs.get("tag_matches") == [
        {
            "token": "table_disagreement",
            "field": "rationale",
            "path": "$[24]",
            "kind": "json_key",
            "char_start": 0,
        }
    ]


def test_untagged_proposal_is_not_falsely_flagged():
    assert find_approval_required_tags(_group(thesis="ordinary support retest")) == ()


def test_repeated_dispatch_does_not_scan_its_own_rejection_audit():
    """Prior audit tokens stay evidence, never become new classifier input."""
    original = _group(
        rationale={"context": {"tags": ["policy_deviation"]}},
        thesis="ordinary support retest",
        strategy="ladder",
    )
    original_matches = find_approval_required_tag_matches(original)
    source_asof = append_auto_approve_rejection_attempt(
        {},
        decisions=[
            {
                "rung_index": 0,
                "eligible": False,
                "reason": "approval_required_tag",
                "policy_version": "2026-08-12.3",
                "tag_matches": original_matches,
            }
        ],
        now=datetime(2026, 8, 14, 0, 0, tzinfo=UTC),
    )

    audit_only = _group(source_asof=source_asof)
    repeated = _group(
        rationale=original.rationale,
        thesis="ordinary support retest",
        strategy="ladder",
        source_asof=source_asof,
    )

    assert find_approval_required_tags(audit_only) == ()
    assert find_approval_required_tags(repeated) == ("policy_deviation",)
    assert find_approval_required_tag_matches(repeated) == original_matches


def test_rejection_projection_drops_untrusted_metadata_without_losing_reason():
    raw_input = "private-metadata-must-not-escape"
    source_asof = {
        "auto_approve_rejections": [
            {
                "evaluated_at": "2026-08-14T00:00:00+00:00",
                "policy_version": raw_input,
                "rungs": [
                    {
                        "rung_index": 0,
                        "reason_code": "approval_required_tag",
                        "inputs": {
                            "policy_version": raw_input,
                            "tag_matches": [
                                {
                                    "token": "policy_deviation",
                                    "field": "rationale",
                                    "path": f"$.{raw_input}",
                                    "kind": "json_value",
                                    "char_start": 0,
                                }
                            ],
                            "error": raw_input,
                        },
                    }
                ],
            }
        ]
    }

    projected = project_auto_approve_rejections(source_asof)

    assert projected == [
        {
            "evaluated_at": "2026-08-14T00:00:00+00:00",
            "rungs": [
                {
                    "rung_index": 0,
                    "reason_code": "approval_required_tag",
                    "inputs": {},
                }
            ],
        }
    ]
    assert raw_input not in json.dumps(projected)
    malformed_time = dict(source_asof["auto_approve_rejections"][0])
    malformed_time["evaluated_at"] = raw_input
    assert (
        project_auto_approve_rejections({"auto_approve_rejections": [malformed_time]})
        == []
    )
    untrusted_reason = dict(source_asof["auto_approve_rejections"][0])
    untrusted_rung = dict(untrusted_reason["rungs"][0])
    untrusted_rung["reason_code"] = raw_input
    untrusted_reason["rungs"] = [untrusted_rung]
    assert (
        project_auto_approve_rejections(
            {"auto_approve_rejections": [untrusted_reason]}
        )[0]["rungs"][0]["reason_code"]
        == "invalid_reason_code"
    )


def test_cap_observation_projection_requires_complete_safe_fields():
    raw_input = "private-cap-observation-material-must-not-escape"
    valid = {
        "rung_index": 0,
        "daily_cap": "800",
        "daily_notional_before": "0",
        "daily_notional_after": "741.41",
        "per_order_cap": "1000",
        "notional": "741.41",
        "policy_version": "2026-08-14.1",
        "content_hash": "51c789434f6a",
        "evaluated_at": "2026-08-14T22:35:00+00:00",
        "private": raw_input,
    }
    incomplete = dict(valid)
    incomplete.pop("daily_notional_after")

    projected = project_auto_approve_cap_observations(
        {"auto_approved": {"cap_observations": [valid, incomplete]}}
    )

    assert projected == [
        {
            "rung_index": 0,
            "daily_cap": "800",
            "daily_notional_before": "0",
            "daily_notional_after": "741.41",
            "per_order_cap": "1000",
            "notional": "741.41",
            "policy_version": "2026-08-14.1",
            "content_hash": "51c789434f6a",
            "evaluated_at": "2026-08-14T22:35:00+00:00",
        }
    ]
    assert raw_input not in json.dumps(projected)


def test_cap_observation_stamp_is_decision_inert_across_26000_fuzz_cases():
    randomizer = random.Random(1244)
    unobserved_limits = replace(_EXPANDED, policy_content_hash=None)
    observed_limits = replace(
        _EXPANDED,
        policy_content_hash="51c789434f6a",
    )
    observation = {
        "rung_index": 0,
        "daily_cap": "800",
        "daily_notional_before": "0",
        "daily_notional_after": "741.41",
        "per_order_cap": "1000",
        "notional": "741.41",
        "policy_version": "2026-08-14.1",
        "content_hash": "51c789434f6a",
        "evaluated_at": "2026-08-14T22:35:00+00:00",
    }
    compared = 0
    mismatches: list[int] = []
    for case in range(26_000):
        group_kwargs = {
            "market": randomizer.choice(["equity_kr", "equity_us", "crypto", "index"]),
            "account_mode": randomizer.choice(
                ["kis_live", "toss_live", "upbit", "unknown"]
            ),
            "order_type": randomizer.choice(["limit", "market", "unknown"]),
            "action": randomizer.choice(["place", "replace", "cancel", None]),
            "exit_intent": randomizer.choice([None, "loss_cut", "other_exit"]),
            "thesis": randomizer.choice(["cap fixture", "", None]),
        }
        rung = _rung(
            side=randomizer.choice(["buy", "sell", "other"]),
            limit_price=randomizer.choice(
                [
                    Decimal("0"),
                    Decimal("741.41"),
                    Decimal("800"),
                    Decimal("1000"),
                ]
            ),
            quantity=randomizer.choice(
                [Decimal("0"), Decimal("1"), Decimal("2"), Decimal("3")]
            ),
        )
        preview = {
            "success": randomizer.choice([True, False, "true", None]),
            "current_price": randomizer.choice(
                [None, "0", "741.41", "800", "not-a-price"]
            ),
            "avg_buy_price": randomizer.choice(
                [None, "700", "741.41", "800", "not-a-price"]
            ),
            "realized_pnl": randomizer.choice([None, "-1", "0", "1", "not-a-price"]),
        }
        daily_notional = Decimal(randomizer.randrange(0, 120_001)) / Decimal("100")
        baseline = evaluate_auto_approve_eligibility(
            group=_group(**group_kwargs, source_asof={}),
            rung=rung,
            preview=preview,
            limits=unobserved_limits,
            daily_notional=daily_notional,
        )
        observed = evaluate_auto_approve_eligibility(
            group=_group(
                **group_kwargs,
                source_asof={"auto_approved": {"cap_observations": [observation]}},
            ),
            rung=rung,
            preview=preview,
            limits=observed_limits,
            daily_notional=daily_notional,
        )
        compared += 1
        if observed != baseline:
            mismatches.append(case)

    print(
        f"decision_differential_cases={compared} decision_mismatches={len(mismatches)}"
    )
    assert compared == 26_000
    assert mismatches == []


def test_tag_match_evidence_records_token_and_structural_location_only():
    group = _group(
        rationale={"context": {"tags": ["policy_deviation"]}},
        thesis="ordinary support retest",
        strategy="ladder",
    )

    decision = evaluate_auto_approve_eligibility(
        group=group,
        rung=_rung(limit_price=Decimal("97000"), quantity=Decimal("1")),
        preview={"success": True, "current_price": "100000"},
        limits=_LIMITS,
        daily_notional=Decimal("0"),
    )

    expected = [
        {
            "token": "policy_deviation",
            "field": "rationale",
            "path": "$.context.tags[0]",
            "kind": "json_value",
            "char_start": 0,
        }
    ]
    assert decision.reason == "approval_required_tag"
    assert decision.details["tag_matches"] == expected
    assert find_approval_required_tag_matches(group) == expected


def test_unserializable_metadata_is_treated_as_tagged():
    class _Hostile:
        def __getattr__(self, name):
            raise RuntimeError("metadata unavailable")

    assert find_approval_required_tags(_Hostile()) == ("policy_deviation",)


@pytest.mark.parametrize(
    ("preview_overrides", "expected_reason"),
    [
        ({"avg_buy_price": None}, "sell_classification_unavailable"),
        ({"avg_buy_price": "0"}, "sell_classification_unavailable"),
        ({"avg_buy_price": "not-a-number"}, "sell_classification_unavailable"),
    ],
)
def test_expanded_unclassifiable_sell_fails_closed(preview_overrides, expected_reason):
    """Mutant ⑥ — an unknown cost basis is not a clearance."""
    preview = _sell_preview()
    preview.update(preview_overrides)
    decision = _evaluate(
        side="sell",
        limit_price=Decimal("105000"),
        quantity=Decimal("1"),
        preview=preview,
    )

    assert decision.eligible is False
    assert decision.reason == expected_reason


def test_expanded_does_not_widen_the_eligible_account_set():
    """Mutant ⑦ — §40차 must not hand auto-approval to a non-cancellable lane."""
    for account_mode, market in (
        ("toss_live", "equity_kr"),
        ("kis_mock", "equity_kr"),
        ("kiwoom_mock", "equity_kr"),
        ("alpaca_paper", "equity_us"),
    ):
        decision = _evaluate(
            group_overrides={"account_mode": account_mode, "market": market},
            limit_price=Decimal("99500"),
            quantity=Decimal("1"),
            preview={"success": True, "current_price": "100000"},
        )

        assert decision.eligible is False
        assert decision.reason == "account_not_veto_capable"


def test_unknown_mode_fails_closed():
    decision = _evaluate(
        limits=AutoApproveLimits(
            min_distance_pct=Decimal("3"),
            per_order_cap=Decimal("200000"),
            daily_cap=Decimal("500000"),
            policy_version="test-policy",
            mode="on",
        ),
        limit_price=Decimal("97000"),
        quantity=Decimal("1"),
        preview={"success": True, "current_price": "100000"},
    )

    assert decision.eligible is False
    assert decision.reason == "unknown_auto_approve_mode"


def test_expanded_still_honours_the_existing_caps():
    per_order = _evaluate(
        limit_price=Decimal("99000"),
        quantity=Decimal("3"),
        preview={"success": True, "current_price": "100000"},
    )
    daily = evaluate_auto_approve_eligibility(
        group=_group(),
        rung=_rung(limit_price=Decimal("99000"), quantity=Decimal("1")),
        preview={"success": True, "current_price": "100000"},
        limits=_EXPANDED,
        daily_notional=Decimal("401001"),
    )

    assert per_order.reason == "per_order_cap_exceeded"
    assert daily.reason == "daily_cap_exceeded"


def test_shipped_default_mode_is_off(monkeypatch):
    """ENV_GATE — the repo ships the expansion inert."""
    from app.core.config import Settings

    assert Settings.model_fields["ORDER_PROPOSALS_AUTO_APPROVE_MODE"].default == "off"
    assert (
        Settings.model_fields["ORDER_PROPOSALS_TOSS_LIVE_VETO_ENABLED"].default is False
    )
    assert limits_for_market("equity_kr").mode == "off"


def test_toss_live_requires_its_separate_default_off_veto_gate(monkeypatch):
    from app.services.order_proposals import auto_approve as module

    blocked = _evaluate(
        group_overrides={"account_mode": "toss_live", "market": "equity_kr"},
        limit_price=Decimal("99500"),
        quantity=Decimal("1"),
        preview={"success": True, "current_price": "100000"},
    )
    monkeypatch.setattr(module.settings, "ORDER_PROPOSALS_TOSS_LIVE_VETO_ENABLED", True)
    allowed = _evaluate(
        group_overrides={"account_mode": "toss_live", "market": "equity_kr"},
        limit_price=Decimal("99500"),
        quantity=Decimal("1"),
        preview={"success": True, "current_price": "100000"},
    )

    assert (blocked.eligible, blocked.reason) == (False, "account_not_veto_capable")
    assert (allowed.eligible, allowed.reason) == (True, "eligible")


def test_auto_veto_card_requires_a_thesis_not_a_strategy_fallback():
    decision = _evaluate(
        group_overrides={"thesis": "", "strategy": "mean_reversion"},
        limit_price=Decimal("99500"),
        quantity=Decimal("1"),
        preview={"success": True, "current_price": "100000"},
    )

    assert (decision.eligible, decision.reason) == (
        False,
        "thesis_required_for_veto_card",
    )


def test_auto_veto_card_has_symbol_quantity_price_and_thesis_fields():
    group = _group(
        proposal_id=uuid.uuid4(),
        symbol="005930",
        side="buy",
        thesis="valuation dislocation",
        valid_until=datetime(2026, 7, 14, 1, 30, tzinfo=UTC),
    )
    binding = build_proposal_dispatch_binding(
        proposal_id=group.proposal_id,
        nonce="fixture-nonce",
        attempt_id=uuid.uuid4(),
        card_kind=ApprovalCardKind.AUTO_VETO,
        current_membership_revision=None,
    )

    text, _keyboard = build_auto_approved_message(
        group=group,
        rungs=[_rung(quantity=Decimal("2"), limit_price=Decimal("97000"))],
        nonce="fixture-nonce",
        policy_version="fixture-policy",
        display_name="삼성전자",
        binding=binding,
    )

    assert "종목: `005930` · 삼성전자" in text
    assert "수량: #1 2" in text
    assert "가격: #1 97000" in text
    assert "핵심 수치: 총수량 2주 / 주문금액 ₩194,000" in text
    assert "근거: valuation dislocation" in text
    assert "유효기간: 10:30 KST (2026-07-14)" in text
    assert "/invest/stocks/kr/005930" in text


def test_auto_veto_missing_thesis_stays_none_and_routes_to_human():
    group = _group(thesis=" ", strategy="mean_reversion")

    assert auto_veto_thesis_summary(group) is None
    decision = _evaluate(
        group_overrides={"thesis": " ", "strategy": "mean_reversion"},
        limit_price=Decimal("99500"),
        quantity=Decimal("1"),
        preview={"success": True, "current_price": "100000"},
    )
    assert (decision.eligible, decision.reason) == (
        False,
        "thesis_required_for_veto_card",
    )


def test_auto_veto_card_raises_when_thesis_is_missing():
    group = _group(
        proposal_id=uuid.uuid4(),
        symbol="005930",
        side="buy",
        thesis=" ",
    )
    binding = build_proposal_dispatch_binding(
        proposal_id=group.proposal_id,
        nonce="fixture-nonce",
        attempt_id=uuid.uuid4(),
        card_kind=ApprovalCardKind.AUTO_VETO,
        current_membership_revision=None,
    )

    with pytest.raises(ValueError, match="non-empty thesis"):
        build_auto_approved_message(
            group=group,
            rungs=[_rung()],
            nonce="fixture-nonce",
            policy_version="fixture-policy",
            binding=binding,
        )


# ---------------------------------------------------------------------------
# §141차 — replace / cancel enter the auto-approve lane
# ---------------------------------------------------------------------------


def _target_group(action, *, target_id="broker-1", snapshot_id=..., **overrides):
    """A cancel/replace group carrying the evidence the real path validates."""
    if snapshot_id is ...:
        snapshot_id = target_id
    source_asof = overrides.pop("source_asof", ...)
    if source_asof is ...:
        source_asof = {
            "target_order_snapshot": {
                "broker_order_id": snapshot_id,
                "symbol": "005930",
                "side": "sell",
                "order_type": "limit",
                "limit_price": "102000",
                "remaining_quantity": "1",
                "status": "open",
                "observed_at": "2026-08-23T02:00:00+00:00",
            }
        }
    return _group(
        action=action,
        target_broker_order_id=target_id,
        source_asof=source_asof,
        **overrides,
    )


def test_s141_replace_runs_the_whole_place_gate_stack():
    """A replace's new rung is priced by exactly the rules a `place` gets."""
    resting = evaluate_auto_approve_eligibility(
        group=_target_group("replace"),
        rung=_rung(limit_price=Decimal("99500"), quantity=Decimal("1")),
        preview={"success": True, "current_price": "100000"},
        limits=_EXPANDED,
        daily_notional=Decimal("0"),
    )

    assert resting.eligible is True
    assert resting.details["action"] == "replace"
    # The replacement's own notional is what the caps meter.
    assert resting.details["notional"] == "99500"
    assert resting.details["daily_notional_after"] == "99500"


def test_s141_replace_over_per_order_cap_still_goes_to_a_card():
    """Requirement ② — the cap is not waived because the rung is a replacement."""
    decision = evaluate_auto_approve_eligibility(
        group=_target_group("replace"),
        # 99500 * 3 = 298500 > per_order_cap 200000
        rung=_rung(limit_price=Decimal("99500"), quantity=Decimal("3")),
        preview={"success": True, "current_price": "100000"},
        limits=_EXPANDED,
        daily_notional=Decimal("0"),
    )

    assert decision.eligible is False
    assert decision.reason == "per_order_cap_exceeded"


def test_s141_replace_over_daily_cap_still_goes_to_a_card():
    decision = evaluate_auto_approve_eligibility(
        group=_target_group("replace"),
        rung=_rung(limit_price=Decimal("99500"), quantity=Decimal("1")),
        preview={"success": True, "current_price": "100000"},
        limits=_EXPANDED,
        daily_notional=Decimal("400501"),  # + 99500 = 500001 > daily_cap
    )

    assert decision.eligible is False
    assert decision.reason == "daily_cap_exceeded"


@pytest.mark.parametrize(
    ("side", "limit_price", "preview", "expected_reason"),
    [
        (
            "buy",
            Decimal("100001"),
            {"success": True, "current_price": "100000"},
            "marketable_not_resting",
        ),
        (
            "buy",
            Decimal("100000"),
            {"success": True, "current_price": "100000"},
            "marketable_not_resting",
        ),
        (
            "sell",
            Decimal("99999"),
            {
                "success": True,
                "current_price": "100000",
                "avg_buy_price": "98000",
            },
            "expected_pnl_not_positive",
        ),
    ],
)
def test_s141_marketable_replace_buy_and_nonprofit_sell_still_go_to_a_card(
    side, limit_price, preview, expected_reason
):
    """§156 does not release a replace without the same objective profit proof."""
    decision = evaluate_auto_approve_eligibility(
        group=_target_group("replace"),
        rung=_rung(side=side, limit_price=limit_price, quantity=Decimal("1")),
        preview=preview,
        limits=_EXPANDED,
        daily_notional=Decimal("0"),
    )

    assert decision.eligible is False
    assert decision.reason == expected_reason


def test_s156_marketable_take_profit_replace_uses_the_same_narrow_exception():
    decision = evaluate_auto_approve_eligibility(
        group=_target_group("replace"),
        rung=_rung(side="sell", limit_price=Decimal("100000"), quantity=Decimal("1")),
        preview={
            "success": True,
            "current_price": "100000",
            "avg_buy_price": "90000",
        },
        limits=_EXPANDED,
        daily_notional=Decimal("0"),
    )

    assert (decision.eligible, decision.reason) == (True, "eligible")
    assert decision.details["marketability"] == "marketable_profit_take"


def test_s141_replace_keeps_the_min_distance_floor_in_off_mode():
    """`off` mode is ROB-871's rules; a replace inherits them, not expanded's."""
    decision = evaluate_auto_approve_eligibility(
        group=_target_group("replace"),
        rung=_rung(limit_price=Decimal("99500"), quantity=Decimal("1")),
        preview={"success": True, "current_price": "100000"},
        limits=_LIMITS,
        daily_notional=Decimal("0"),
    )

    assert decision.eligible is False
    assert decision.reason == "distance_below_minimum"


def test_s141_replace_sell_must_still_prove_net_profit():
    """Break-even band and round-trip cost apply to a replacement sell too."""
    inside_band = evaluate_auto_approve_eligibility(
        group=_target_group("replace"),
        rung=_rung(side="sell", limit_price=Decimal("98500"), quantity=Decimal("1")),
        preview={
            "success": True,
            "current_price": "98000",
            "avg_buy_price": "98000",
        },
        limits=_EXPANDED,
        daily_notional=Decimal("0"),
    )
    unprofitable = evaluate_auto_approve_eligibility(
        group=_target_group("replace"),
        rung=_rung(side="sell", limit_price=Decimal("99000"), quantity=Decimal("1")),
        preview={
            "success": True,
            "current_price": "98000",
            "avg_buy_price": "98000",
        },
        limits=_EXPANDED,
        daily_notional=Decimal("0"),
    )

    assert (inside_band.eligible, inside_band.reason) == (False, "breakeven_band")
    assert (unprofitable.eligible, unprofitable.reason) == (
        False,
        "expected_pnl_not_positive",
    )


def test_s141_replace_still_needs_a_successful_fresh_preview():
    decision = evaluate_auto_approve_eligibility(
        group=_target_group("replace"),
        rung=_rung(limit_price=Decimal("99500"), quantity=Decimal("1")),
        preview={"success": False, "error": "guard"},
        limits=_EXPANDED,
        daily_notional=Decimal("0"),
    )

    assert decision.eligible is False
    assert decision.reason == "preview_guard_failed"


def test_s141_cancel_is_auto_approved_and_consumes_no_daily_budget():
    """Requirement ③ — self-owned target + clean tag scan is enough."""
    decision = evaluate_auto_approve_eligibility(
        group=_target_group("cancel"),
        rung=_rung(side="sell", limit_price=Decimal("102000"), quantity=Decimal("1")),
        preview={},  # a cancel places no order, so there is nothing to preview
        limits=_EXPANDED,
        daily_notional=Decimal("450000"),
    )

    assert decision.eligible is True
    assert decision.reason == "eligible"
    assert decision.details["action"] == "cancel"
    assert decision.details["notional"] == "0"
    # Cancelling reduces exposure: the running daily total must not move.
    assert decision.details["daily_notional_before"] == "450000"
    assert decision.details["daily_notional_after"] == "450000"


def test_s141_cancel_is_auto_approved_even_over_the_daily_cap():
    """The amount gates have no subject — a cancel buys nothing."""
    decision = evaluate_auto_approve_eligibility(
        group=_target_group("cancel"),
        rung=_rung(side="sell", limit_price=Decimal("999999"), quantity=Decimal("99")),
        preview={},
        limits=_EXPANDED,
        daily_notional=Decimal("500000"),  # already at daily_cap
    )

    assert decision.eligible is True
    assert decision.details["daily_notional_after"] == "500000"


def test_s141_cancel_of_someone_elses_order_is_rejected():
    """Requirement ③ — a target this proposal cannot prove it owns fails closed.

    The authoritative ownership proof is the broker read in
    ``revalidation._validate_target_action`` (it looks the order id up in *this
    account's* order history). This classifier refuses to clear a target action
    whose evidence is absent or points somewhere other than the id being
    cancelled, so a caller that skipped that read cannot auto-approve one.
    """
    foreign_snapshot = evaluate_auto_approve_eligibility(
        group=_target_group("cancel", target_id="broker-1", snapshot_id="broker-999"),
        rung=_rung(side="sell", limit_price=Decimal("102000"), quantity=Decimal("1")),
        preview={},
        limits=_EXPANDED,
        daily_notional=Decimal("0"),
    )
    no_snapshot = evaluate_auto_approve_eligibility(
        group=_target_group("cancel", source_asof={}),
        rung=_rung(side="sell", limit_price=Decimal("102000"), quantity=Decimal("1")),
        preview={},
        limits=_EXPANDED,
        daily_notional=Decimal("0"),
    )
    no_target_id = evaluate_auto_approve_eligibility(
        group=_target_group("cancel", target_id="   "),
        rung=_rung(side="sell", limit_price=Decimal("102000"), quantity=Decimal("1")),
        preview={},
        limits=_EXPANDED,
        daily_notional=Decimal("0"),
    )

    assert foreign_snapshot.eligible is False
    assert foreign_snapshot.reason == "target_evidence_missing"
    assert foreign_snapshot.details["target_evidence"] == "snapshot_mismatch"
    assert no_snapshot.reason == "target_evidence_missing"
    assert no_snapshot.details["target_evidence"] == "snapshot_missing"
    assert no_target_id.reason == "target_evidence_missing"
    assert no_target_id.details["target_evidence"] == "order_id_missing"


@pytest.mark.parametrize("action", ["cancel", "replace"])
@pytest.mark.parametrize(
    ("group_overrides", "expected_reason"),
    [
        ({"exit_intent": "loss_cut"}, "loss_cut_intent"),
        ({"exit_intent": "defensive_trim"}, "exit_intent_present"),
        ({"thesis": "policy_deviation applied"}, "approval_required_tag"),
        ({"account_mode": "toss_live"}, "account_not_veto_capable"),
        ({"thesis": "  "}, "thesis_required_for_veto_card"),
    ],
)
def test_s141_unrelaxed_gates_still_reject_cancel_and_replace(
    action, group_overrides, expected_reason
):
    """Requirement ④ — §141차 removed one exclusion, not the safety stack."""
    decision = evaluate_auto_approve_eligibility(
        group=_target_group(action, **group_overrides),
        rung=_rung(limit_price=Decimal("99500"), quantity=Decimal("1")),
        preview={"success": True, "current_price": "100000"},
        limits=_EXPANDED,
        daily_notional=Decimal("0"),
    )

    assert decision.eligible is False
    assert decision.reason == expected_reason


def test_s141_cancel_ignores_order_type_but_replace_does_not():
    """A cancel places no order, so it has no order type to constrain."""
    cancel = evaluate_auto_approve_eligibility(
        group=_target_group("cancel", order_type="market"),
        rung=_rung(side="sell", limit_price=Decimal("102000"), quantity=Decimal("1")),
        preview={},
        limits=_EXPANDED,
        daily_notional=Decimal("0"),
    )
    replace = evaluate_auto_approve_eligibility(
        group=_target_group("replace", order_type="market"),
        rung=_rung(limit_price=Decimal("99500"), quantity=Decimal("1")),
        preview={"success": True, "current_price": "100000"},
        limits=_EXPANDED,
        daily_notional=Decimal("0"),
    )

    assert cancel.eligible is True
    assert (replace.eligible, replace.reason) == (False, "order_type_not_limit")


def test_s141_unknown_action_still_fails_closed():
    decision = evaluate_auto_approve_eligibility(
        group=_target_group("amend"),
        rung=_rung(),
        preview={"success": True, "current_price": "100000"},
        limits=_EXPANDED,
        daily_notional=Decimal("0"),
    )

    assert decision.eligible is False
    assert decision.reason == "action_not_supported"
    assert decision.details["action"] == "unrecognized"


def test_s141_cancel_card_has_no_veto_button():
    """A cancel cannot be un-cancelled; offering an undo would be a lie."""
    group = _target_group(
        "cancel",
        proposal_id=uuid.uuid4(),
        symbol="005930",
        side="sell",
        thesis="ladder no longer valid",
        valid_until=datetime(2026, 8, 23, 4, 0, tzinfo=UTC),
    )
    binding = build_proposal_dispatch_binding(
        proposal_id=group.proposal_id,
        nonce="fixture-nonce",
        attempt_id=uuid.uuid4(),
        card_kind=ApprovalCardKind.AUTO_VETO,
        current_membership_revision=None,
    )

    text, keyboard = build_auto_approved_message(
        group=group,
        rungs=[
            _rung(side="sell", quantity=Decimal("1"), limit_price=Decimal("102000"))
        ],
        nonce="fixture-nonce",
        policy_version="fixture-policy",
        binding=binding,
    )

    assert "자동 취소됨" in text
    assert "대상 주문: `broker-1`" in text
    buttons = [button for row in keyboard["inline_keyboard"] for button in row]
    assert not any("callback_data" in button for button in buttons)
    assert all(button["text"] != "취소" for button in buttons)


def test_s141_replace_card_keeps_the_veto_button():
    """The replacement rung IS live, so the veto still has a subject."""
    group = _target_group(
        "replace",
        proposal_id=uuid.uuid4(),
        symbol="005930",
        side="sell",
        thesis="reprice the ladder",
        valid_until=datetime(2026, 8, 23, 4, 0, tzinfo=UTC),
    )
    binding = build_proposal_dispatch_binding(
        proposal_id=group.proposal_id,
        nonce="fixture-nonce",
        attempt_id=uuid.uuid4(),
        card_kind=ApprovalCardKind.AUTO_VETO,
        current_membership_revision=None,
    )

    text, keyboard = build_auto_approved_message(
        group=group,
        rungs=[
            _rung(side="sell", quantity=Decimal("1"), limit_price=Decimal("102000"))
        ],
        nonce="fixture-nonce",
        policy_version="fixture-policy",
        binding=binding,
    )

    assert "자동 정정 접수됨" in text
    buttons = [button for row in keyboard["inline_keyboard"] for button in row]
    assert any(
        button["text"] == "취소" and "callback_data" in button for button in buttons
    )


def test_policy_caps_match_the_operator_declared_limits():
    kr = limits_for_market("equity_kr")
    us = limits_for_market("equity_us")
    crypto = limits_for_market("crypto")

    assert kr is not None
    assert us is not None
    assert crypto is not None
    # The buy sizing bands remain unchanged; §106차 intentionally lifts the
    # approval caps independently of those bands.
    # §106차 (2026-08-19): daily caps no longer constrict the approval lane;
    # per-order caps remain the maximum-loss boundary for one automation error.
    assert (kr.per_order_cap, kr.daily_cap) == (Decimal("2000000"), Decimal("5000000"))
    assert (us.per_order_cap, us.daily_cap) == (Decimal("1500"), Decimal("20000"))
    # §145차 (2026-08-19 caps re-opened on the crypto lane 2026-08-23): the
    # operator re-defined the one-automation-error boundary at 5M, with the
    # daily cap kept proportional so the §71차 demotion cannot reappear.
    assert (crypto.per_order_cap, crypto.daily_cap) == (
        Decimal("5000000"),
        Decimal("10000000"),
    )


def test_policy_cost_rate_cannot_be_edited_below_the_code_floor(monkeypatch):
    """FEE_RATE — a cheaper YAML must not widen the profit-take test."""
    from app.services.order_proposals import auto_approve as module

    cheap = SimpleNamespace(
        version="probe",
        order_proposals=SimpleNamespace(
            auto_approve=SimpleNamespace(
                min_distance_pct=3,
                per_order_cap={"kr": 200000, "us": 150, "crypto": 100000},
                daily_cap={"kr": 500000, "us": 400, "crypto": 300000},
                breakeven_band_pct=1,
                round_trip_cost_bps={"kr": 0, "us": 0, "crypto": 0},
            )
        ),
    )
    monkeypatch.setattr(module, "load_trading_policy", lambda: cheap)

    assert limits_for_market("equity_kr").round_trip_cost_bps == Decimal("47.4")
    assert limits_for_market("equity_us").round_trip_cost_bps == Decimal("90")
    assert limits_for_market("crypto").round_trip_cost_bps == Decimal("10")


def test_expanded_mode_flows_from_settings(monkeypatch):
    from app.services.order_proposals import auto_approve as module

    monkeypatch.setattr(
        module.settings, "ORDER_PROPOSALS_AUTO_APPROVE_MODE", "expanded"
    )

    assert limits_for_market("equity_kr").mode == "expanded"


@pytest.mark.asyncio
async def test_daily_notional_uses_auto_approval_time_not_create_time(db_session):
    service = OrderProposalsService(db_session)
    now = datetime.now(UTC)
    account_id = f"daily-{uuid.uuid4()}"

    for approved_at in (now, now - timedelta(days=1)):
        await service.create_proposal(
            symbol="005930",
            market="equity_kr",
            account_mode="kis_live",
            broker_account_id=account_id,
            side="buy",
            order_type="limit",
            proposer="p",
            rungs=[RungInput(0, "buy", Decimal("1"), Decimal("200000"), None)],
            source_asof={
                "auto_approved": {
                    "policy_version": "test-policy",
                    "approved_at": approved_at.isoformat(),
                    "eligibility": [],
                    "outcomes": ["submitted_resting"],
                }
            },
        )
    await service.create_proposal(
        symbol="AAPL",
        market="equity_us",
        account_mode="kis_live",
        broker_account_id=account_id,
        side="buy",
        order_type="limit",
        proposer="p",
        rungs=[RungInput(0, "buy", Decimal("1"), Decimal("100"), None)],
        source_asof={
            "auto_approved": {
                "policy_version": "test-policy",
                "approved_at": now.isoformat(),
                "eligibility": [],
                "outcomes": ["submitted_resting"],
            }
        },
    )
    await db_session.commit()
    probe = await service.create_proposal(
        symbol="000660",
        market="equity_kr",
        account_mode="kis_live",
        broker_account_id=account_id,
        side="buy",
        order_type="limit",
        proposer="p",
        rungs=[RungInput(0, "buy", Decimal("1"), Decimal("1"), None)],
    )

    total = await service.auto_approved_daily_notional(probe, now=now)

    assert total == Decimal("200000")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("market", "parking_symbol", "ordinary_symbol"),
    [
        ("equity_us", "SGOV", "QQQ"),
        ("equity_kr", "459580", "005930"),
    ],
)
async def test_daily_notional_excludes_only_durably_marked_expanded_parking_rungs(
    db_session, market, parking_symbol, ordinary_symbol
):
    """§S170 contribution gate: legacy/off/non-parking rows still consume budget."""
    service = OrderProposalsService(db_session)
    now = datetime.now(UTC)
    account_id = f"parking-daily-{uuid.uuid4()}"

    async def _approved(*, symbol, side="buy", price, eligibility):
        await service.create_proposal(
            symbol=symbol,
            market=market,
            account_mode="kis_live",
            broker_account_id=account_id,
            side=side,
            order_type="limit",
            proposer="p",
            rungs=[RungInput(0, side, Decimal("1"), price, None)],
            source_asof={
                "auto_approved": {
                    "policy_version": "test-policy",
                    "approved_at": now.isoformat(),
                    "eligibility": eligibility,
                    "outcomes": ["submitted_resting"],
                }
            },
        )

    # The precise writer marker plus the same scope predicate is the only
    # durable contribution exemption.
    await _approved(
        symbol=parking_symbol,
        price=Decimal("100"),
        eligibility=[{"rung_index": 0, "mode": "expanded", "daily_cap_exempt": True}],
    )
    await _approved(
        symbol=parking_symbol,
        side="sell",
        price=Decimal("150"),
        eligibility=[{"rung_index": 0, "mode": "expanded", "daily_cap_exempt": True}],
    )
    # A legacy parking row and a forged/old off-mode marker remain charged.
    await _approved(symbol=parking_symbol, price=Decimal("200"), eligibility=[])
    await _approved(
        symbol=parking_symbol,
        price=Decimal("300"),
        eligibility=[{"rung_index": 0, "mode": "off", "daily_cap_exempt": True}],
    )
    # The durable marker alone can never exempt an out-of-scope ticker.
    await _approved(
        symbol=ordinary_symbol,
        price=Decimal("400"),
        eligibility=[{"rung_index": 0, "mode": "expanded", "daily_cap_exempt": True}],
    )
    await db_session.commit()

    probe = await service.create_proposal(
        symbol=ordinary_symbol,
        market=market,
        account_mode="kis_live",
        broker_account_id=account_id,
        side="buy",
        order_type="limit",
        proposer="p",
        rungs=[RungInput(0, "buy", Decimal("1"), Decimal("1"), None)],
    )

    assert await service.auto_approved_daily_notional(probe, now=now) == Decimal("900")


@pytest.mark.asyncio
async def test_parking_notional_counts_only_same_day_parking_buys(db_session):
    """§163차 재작업 1 — the durable half of the cumulative parking cap.

    The balance cannot see an accepted-but-unfilled parking buy (KIS drops
    zero-quantity rows), so this durable sum is what stops a second proposal
    from re-metering the same money from zero. It must count parking BUYS on
    this account and market today, and nothing else.
    """
    service = OrderProposalsService(db_session)
    now = datetime.now(UTC)
    account_id = f"parking-{uuid.uuid4()}"

    async def _approved(*, symbol, side, price, approved_at=None, market="equity_us"):
        await service.create_proposal(
            symbol=symbol,
            market=market,
            account_mode="kis_live",
            broker_account_id=account_id,
            side=side,
            order_type="limit",
            proposer="p",
            rungs=[RungInput(0, side, Decimal("10"), price, None)],
            source_asof={
                "auto_approved": {
                    "policy_version": "test-policy",
                    "approved_at": (approved_at or now).isoformat(),
                    "eligibility": [],
                    "outcomes": ["submitted_resting"],
                }
            },
        )

    await _approved(symbol="SGOV", side="buy", price=Decimal("100"))  # 1000 ✓
    # Lenient exposure matching: approved under the ordinary gates, spelled
    # loosely, but it is real parking exposure all the same.
    await _approved(symbol=" sgov ", side="buy", price=Decimal("50"))  # 500 ✓
    await _approved(symbol="BIL", side="buy", price=Decimal("20"))  # 200 ✓
    await _approved(symbol="SGOV", side="sell", price=Decimal("999"))  # sell ✗
    await _approved(symbol="SGOVX", side="buy", price=Decimal("999"))  # other ✗
    await _approved(symbol="SPY", side="buy", price=Decimal("999"))  # other ✗
    await _approved(
        symbol="SGOV",
        side="buy",
        price=Decimal("999"),
        approved_at=now - timedelta(days=1),
    )  # yesterday ✗
    await _approved(
        symbol="SGOV", side="buy", price=Decimal("999"), market="equity_kr"
    )  # other market ✗
    await db_session.commit()

    probe = await service.create_proposal(
        symbol="SGOV",
        market="equity_us",
        account_mode="kis_live",
        broker_account_id=account_id,
        side="buy",
        order_type="limit",
        proposer="p",
        rungs=[RungInput(0, "buy", Decimal("1"), Decimal("1"), None)],
    )

    assert await service.auto_approved_parking_notional(probe, now=now) == Decimal(
        "1700"
    )


@pytest.mark.asyncio
async def test_parking_notional_is_scoped_to_the_same_broker_account(db_session):
    service = OrderProposalsService(db_session)
    now = datetime.now(UTC)
    other_account = f"parking-other-{uuid.uuid4()}"
    await service.create_proposal(
        symbol="SGOV",
        market="equity_us",
        account_mode="kis_live",
        broker_account_id=other_account,
        side="buy",
        order_type="limit",
        proposer="p",
        rungs=[RungInput(0, "buy", Decimal("10"), Decimal("100"), None)],
        source_asof={
            "auto_approved": {
                "policy_version": "test-policy",
                "approved_at": now.isoformat(),
                "eligibility": [],
                "outcomes": ["submitted_resting"],
            }
        },
    )
    await db_session.commit()

    probe = await service.create_proposal(
        symbol="SGOV",
        market="equity_us",
        account_mode="kis_live",
        broker_account_id=f"parking-mine-{uuid.uuid4()}",
        side="buy",
        order_type="limit",
        proposer="p",
        rungs=[RungInput(0, "buy", Decimal("1"), Decimal("1"), None)],
    )

    assert await service.auto_approved_parking_notional(probe, now=now) == Decimal("0")


@pytest.mark.asyncio
async def test_parking_notional_counts_kr_pair_only_from_the_same_durable_query(
    db_session,
):
    """§170차 — KR uses the same durable ledger query, pair-bound at its caller."""
    service = OrderProposalsService(db_session)
    now = datetime.now(UTC)
    account_id = f"parking-kr-{uuid.uuid4()}"

    async def _approved(*, symbol, market, price):
        await service.create_proposal(
            symbol=symbol,
            market=market,
            account_mode="kis_live",
            broker_account_id=account_id,
            side="buy",
            order_type="limit",
            proposer="p",
            rungs=[RungInput(0, "buy", Decimal("10"), price, None)],
            source_asof={
                "auto_approved": {
                    "policy_version": "test-policy",
                    "approved_at": now.isoformat(),
                    "eligibility": [],
                    "outcomes": ["submitted_resting"],
                }
            },
        )

    await _approved(symbol="459580", market="equity_kr", price=Decimal("10000"))
    await _approved(symbol="357870", market="equity_kr", price=Decimal("5000"))
    await _approved(symbol="459580", market="equity_us", price=Decimal("999999"))
    await _approved(symbol="SGOV", market="equity_kr", price=Decimal("999999"))
    await _approved(symbol="SGOV", market="equity_us", price=Decimal("999999"))
    await db_session.commit()

    probe = await service.create_proposal(
        symbol="357870",
        market="equity_kr",
        account_mode="kis_live",
        broker_account_id=account_id,
        side="buy",
        order_type="limit",
        proposer="p",
        rungs=[RungInput(0, "buy", Decimal("1"), Decimal("1"), None)],
    )

    assert await service.auto_approved_parking_notional(probe, now=now) == Decimal(
        "150000"
    )


@pytest.mark.asyncio
async def test_toss_kr_parking_notional_excludes_kis_and_other_toss_accounts(
    db_session,
):
    """The durable WHERE is an actual Toss account×market scope, not a label."""
    service = OrderProposalsService(db_session)
    now = datetime.now(UTC)

    async def _approved(*, account_mode, broker_account_id, symbol, price):
        await service.create_proposal(
            symbol=symbol,
            market="equity_kr",
            account_mode=account_mode,
            broker_account_id=broker_account_id,
            side="buy",
            order_type="limit",
            proposer="p",
            rungs=[RungInput(0, "buy", Decimal("10"), price, None)],
            source_asof={
                "auto_approved": {
                    "policy_version": "test-policy",
                    "approved_at": now.isoformat(),
                    "eligibility": [],
                    "outcomes": ["submitted_resting"],
                }
            },
        )

    # The Toss account's two allowed symbols share one 11m KRW durable meter.
    await _approved(
        account_mode="toss_live",
        broker_account_id="731",
        symbol="459580",
        price=Decimal("800000"),
    )
    await _approved(
        account_mode="toss_live",
        broker_account_id="731",
        symbol="357870",
        price=Decimal("300000"),
    )
    # Same textual ID on KIS and another Toss account are both out of scope.
    await _approved(
        account_mode="kis_live",
        broker_account_id="731",
        symbol="459580",
        price=Decimal("999999"),
    )
    await _approved(
        account_mode="toss_live",
        broker_account_id="other",
        symbol="459580",
        price=Decimal("500000"),
    )
    await db_session.commit()

    probe = await service.create_proposal(
        symbol="459580",
        market="equity_kr",
        account_mode="toss_live",
        broker_account_id="731",
        side="buy",
        order_type="limit",
        proposer="p",
        rungs=[RungInput(0, "buy", Decimal("1"), Decimal("1"), None)],
    )

    assert await service.auto_approved_parking_notional(probe, now=now) == Decimal(
        "11000000"
    )


@pytest.mark.asyncio
async def test_kis_and_toss_us_parking_faces_have_independent_durable_caps(
    db_session,
):
    """KIS US and Toss US do not consume one another's USD 20,000 cumulative meter."""
    service = OrderProposalsService(db_session)
    now = datetime.now(UTC)
    account_id = "731"

    async def _approved(*, account_mode, symbol, price):
        await service.create_proposal(
            symbol=symbol,
            market="equity_us",
            account_mode=account_mode,
            broker_account_id=account_id,
            side="buy",
            order_type="limit",
            proposer="parking-us-faces",
            rungs=[RungInput(0, "buy", Decimal("100"), price, None)],
            source_asof={
                "auto_approved": {
                    "policy_version": "test-policy",
                    "approved_at": now.isoformat(),
                    "eligibility": [],
                    "outcomes": ["submitted_resting"],
                }
            },
        )

    # Same textual account label, separate account-mode faces. If the query
    # lost its account_mode predicate, each side would incorrectly read 20k.
    await _approved(account_mode="kis_live", symbol="SGOV", price=Decimal("100"))
    await _approved(account_mode="toss_live", symbol="BIL", price=Decimal("100"))
    # Same Toss account, different market, must also stay outside the US face.
    await service.create_proposal(
        symbol="459580",
        market="equity_kr",
        account_mode="toss_live",
        broker_account_id=account_id,
        side="buy",
        order_type="limit",
        proposer="parking-us-faces",
        rungs=[RungInput(0, "buy", Decimal("1"), Decimal("999999"), None)],
        source_asof={
            "auto_approved": {
                "policy_version": "test-policy",
                "approved_at": now.isoformat(),
                "eligibility": [],
                "outcomes": ["submitted_resting"],
            }
        },
    )
    await db_session.commit()

    kis_probe = await service.create_proposal(
        symbol="SGOV",
        market="equity_us",
        account_mode="kis_live",
        broker_account_id=account_id,
        side="buy",
        order_type="limit",
        proposer="parking-us-faces-probe",
        rungs=[RungInput(0, "buy", Decimal("1"), Decimal("1"), None)],
    )
    toss_probe = await service.create_proposal(
        symbol="BIL",
        market="equity_us",
        account_mode="toss_live",
        broker_account_id=account_id,
        side="buy",
        order_type="limit",
        proposer="parking-us-faces-probe",
        rungs=[RungInput(0, "buy", Decimal("1"), Decimal("1"), None)],
    )

    assert await service.auto_approved_parking_notional(kis_probe, now=now) == Decimal(
        "10000"
    )
    assert await service.auto_approved_parking_notional(toss_probe, now=now) == Decimal(
        "10000"
    )


@pytest.mark.asyncio
async def test_daily_notional_reuses_durable_execution_price_cap_observation(
    db_session,
):
    """A later dispatch must retain §156's execution-price daily charge."""
    service = OrderProposalsService(db_session)
    now = datetime.now(UTC)
    account_id = f"execution-cap-{uuid.uuid4()}"
    limits = AutoApproveLimits(
        min_distance_pct=Decimal("3"),
        per_order_cap=Decimal("2000000"),
        daily_cap=Decimal("5000000"),
        policy_version="2026-08-28.1",
        mode="expanded",
        breakeven_band_pct=Decimal("1"),
        round_trip_cost_bps=Decimal("200"),
        policy_content_hash="a" * 12,
    )
    group = await service.create_proposal(
        symbol="005930",
        market="equity_kr",
        account_mode="kis_live",
        broker_account_id=account_id,
        side="sell",
        order_type="limit",
        proposer="execution-cap-fixture",
        thesis="durable execution-price cap observation",
        rungs=[RungInput(0, "sell", Decimal("10000"), Decimal("100"), None)],
    )
    decision = evaluate_auto_approve_eligibility(
        group=group,
        rung=(await service.get_proposal(group.proposal_id))[1][0],
        preview=_sell_preview(current_price="200", avg_buy_price="1"),
        limits=limits,
        daily_notional=Decimal("0"),
    )
    assert (decision.eligible, decision.details["notional"]) == (True, "2000000")
    await service.record_auto_approval(
        group.proposal_id,
        policy_version=limits.policy_version,
        policy_content_hash=limits.policy_content_hash,
        eligibility=[
            {
                "rung_index": 0,
                "eligible": decision.eligible,
                "reason": decision.reason,
                **decision.details,
            }
        ],
        outcomes=["submitted_resting"],
        now=now,
        evaluated_at=now,
    )
    await db_session.commit()

    probe = await service.create_proposal(
        symbol="000660",
        market="equity_kr",
        account_mode="kis_live",
        broker_account_id=account_id,
        side="buy",
        order_type="limit",
        proposer="execution-cap-probe",
        rungs=[RungInput(0, "buy", Decimal("1"), Decimal("1"), None)],
    )

    assert await service.auto_approved_daily_notional(probe, now=now) == Decimal(
        "2000000"
    )


# ---------------------------------------------------------------------------
# #1053 — rejection audit keeps the Toss preview price_context_message
# ---------------------------------------------------------------------------
#
# Desk incident (035720 card ffb19fa0, 09:13): auto-approve rejected
# ``price_or_quantity_missing`` on ``current_price`` after a transient
# ``client.prices`` failure inside the Toss preview. The preview emitted the
# diagnostic ``price_context_message`` (orders_toss_variants.py:
# ``_preview_price_context`` -> ``response["price_context_message"]``) but the
# rejection record kept only the reason code, so the transient cause was
# unprovable after the fact.

_PRICE_CONTEXT_MESSAGE = "Failed to retrieve current price for 035720: boom"


def _flatten_decision(decision, rung_index=0):
    """Mirror dispatch's eligibility-gate closure exactly."""
    return {
        "rung_index": rung_index,
        "eligible": decision.eligible,
        "reason": decision.reason,
        **decision.details,
    }


def _stored_source_asof(decisions):
    source_asof = append_auto_approve_rejection_attempt(
        {},
        decisions=decisions,
        now=datetime(2026, 9, 30, 9, 13, tzinfo=UTC),
    )
    # Round-trip through JSON as the JSONB column would.
    return json.loads(json.dumps(source_asof))


def _decide_price_missing(preview):
    return evaluate_auto_approve_eligibility(
        group=_group(),
        rung=_rung(),
        preview=preview,
        limits=_LIMITS,
        daily_notional=Decimal("0"),
    )


def test_price_missing_rejection_stores_preview_price_context_message():
    """The incident row: missing current_price with a transient cause."""
    decision = _decide_price_missing(
        {"success": True, "price_context_message": _PRICE_CONTEXT_MESSAGE}
    )

    assert (decision.eligible, decision.reason) == (False, "price_or_quantity_missing")
    assert decision.details["price_context_message"] == _PRICE_CONTEXT_MESSAGE

    [attempt] = project_auto_approve_rejections(
        _stored_source_asof([_flatten_decision(decision)])
    )
    [rung] = attempt["rungs"]
    assert rung["reason_code"] == "price_or_quantity_missing"
    assert rung["inputs"]["missing_inputs"] == ["current_price"]
    assert rung["inputs"]["price_context_message"] == _PRICE_CONTEXT_MESSAGE


def test_price_missing_rejection_without_message_stores_nothing_new():
    decision = _decide_price_missing({"success": True})

    assert (decision.eligible, decision.reason) == (False, "price_or_quantity_missing")
    assert "price_context_message" not in decision.details

    [attempt] = project_auto_approve_rejections(
        _stored_source_asof([_flatten_decision(decision)])
    )
    inputs = attempt["rungs"][0]["inputs"]
    assert inputs["missing_inputs"] == ["current_price"]
    assert "price_context_message" not in inputs


def test_oversize_price_context_message_is_truncated_to_fixed_bound():
    oversized = "Failed to retrieve current price for 035720: " + "x" * 400
    decision = _decide_price_missing(
        {"success": True, "price_context_message": oversized}
    )

    [attempt] = project_auto_approve_rejections(
        _stored_source_asof([_flatten_decision(decision)])
    )
    stored = attempt["rungs"][0]["inputs"]["price_context_message"]
    normalized = " ".join(oversized.split())
    assert stored == normalized[: _MAX_PRICE_CONTEXT_MESSAGE_LEN - 1] + "…"
    assert len(stored) == _MAX_PRICE_CONTEXT_MESSAGE_LEN


def test_price_context_message_is_whitespace_normalized_and_bounded():
    messy = "\n  Failed to retrieve   current price \t for 035720 \n"
    decision = _decide_price_missing({"success": True, "price_context_message": messy})

    [attempt] = project_auto_approve_rejections(
        _stored_source_asof([_flatten_decision(decision)])
    )
    stored = attempt["rungs"][0]["inputs"]["price_context_message"]
    assert stored == "Failed to retrieve current price for 035720"


def test_price_context_message_strips_control_characters():
    """Postgres jsonb rejects NUL; control chars must not reach the write."""
    messy = "Failed to retrieve current price\x00 for 035720\x1b[B now"
    decision = _decide_price_missing({"success": True, "price_context_message": messy})

    [attempt] = project_auto_approve_rejections(
        _stored_source_asof([_flatten_decision(decision)])
    )
    stored = attempt["rungs"][0]["inputs"]["price_context_message"]
    assert "\x00" not in stored
    assert "\x1b" not in stored
    assert stored == "Failed to retrieve current price for 035720[B now"


@pytest.mark.parametrize(
    ("preview", "rung_overrides", "expected_reason"),
    [
        (
            {"success": False, "error": "sell guard"},
            {},
            "preview_guard_failed",
        ),
        (
            {"success": True, "current_price": "100000"},
            {"quantity": Decimal("3")},
            "per_order_cap_exceeded",
        ),
    ],
)
def test_other_reject_reasons_also_store_the_preview_message(
    preview, rung_overrides, expected_reason
):
    """The message is attached in reject(), so every reason carries it."""
    decision = evaluate_auto_approve_eligibility(
        group=_group(),
        rung=_rung(**rung_overrides),
        preview={**preview, "price_context_message": _PRICE_CONTEXT_MESSAGE},
        limits=_LIMITS,
        daily_notional=Decimal("0"),
    )

    assert (decision.eligible, decision.reason) == (False, expected_reason)
    [attempt] = project_auto_approve_rejections(
        _stored_source_asof([_flatten_decision(decision)])
    )
    rung = attempt["rungs"][0]
    assert rung["reason_code"] == expected_reason
    assert rung["inputs"]["price_context_message"] == _PRICE_CONTEXT_MESSAGE


def test_non_string_or_blank_price_context_message_is_dropped():
    for bad in ({"raw": "payload"}, ["not", "a", "string"], "   ", 42):
        decision = _decide_price_missing(
            {"success": True, "price_context_message": bad}
        )
        assert "price_context_message" not in decision.details
        [attempt] = project_auto_approve_rejections(
            _stored_source_asof([_flatten_decision(decision)])
        )
        assert "price_context_message" not in attempt["rungs"][0]["inputs"]


def test_only_the_message_string_is_stored_no_preview_payload_leak():
    """A preview carrying broker-shaped payloads must not leak them."""
    preview = {
        "success": True,
        "price_context_message": _PRICE_CONTEXT_MESSAGE,
        "raw_response": {"headers": {"authorization": "Bearer SECRET-TOKEN-1"}},
        "orderbook": {"asks": [["101", "5"]]},
        "warnings": ["price_context_unavailable"],
    }
    decision = _decide_price_missing(preview)

    source_asof = _stored_source_asof([_flatten_decision(decision)])
    blob = json.dumps(source_asof)
    assert "SECRET-TOKEN-1" not in blob
    assert "raw_response" not in blob
    assert "orderbook" not in blob
    assert "price_context_unavailable" not in blob

    [attempt] = project_auto_approve_rejections(source_asof)
    inputs = attempt["rungs"][0]["inputs"]
    assert inputs["price_context_message"] == _PRICE_CONTEXT_MESSAGE


def test_price_context_message_does_not_change_the_eligibility_decision():
    without = _decide_price_missing({"success": True})
    with_ = _decide_price_missing(
        {"success": True, "price_context_message": _PRICE_CONTEXT_MESSAGE}
    )

    assert (with_.eligible, with_.reason) == (without.eligible, without.reason)
    stripped = {
        key: value
        for key, value in with_.details.items()
        if key != "price_context_message"
    }
    assert stripped == without.details

    stored_with = project_auto_approve_rejections(
        _stored_source_asof([_flatten_decision(with_)])
    )[0]["rungs"][0]
    stored_without = project_auto_approve_rejections(
        _stored_source_asof([_flatten_decision(without)])
    )[0]["rungs"][0]
    assert stored_with["reason_code"] == stored_without["reason_code"]
    assert {
        key: value
        for key, value in stored_with["inputs"].items()
        if key != "price_context_message"
    } == stored_without["inputs"]


def test_eligible_decision_never_carries_the_message():
    """An approval never records the diagnostic, even if a preview shows one."""
    decision = evaluate_auto_approve_eligibility(
        group=_group(),
        rung=_rung(),
        preview={
            "success": True,
            "current_price": "100000",
            "price_context_message": "stale diagnostic",
        },
        limits=_LIMITS,
        daily_notional=Decimal("0"),
    )

    assert decision.eligible is True
    assert "price_context_message" not in decision.details


def test_eligibility_error_fallback_row_keeps_preview_message():
    """A gate exception still had a preview: the fallback row keeps its message."""
    outcomes = [
        RungOutcome(
            0,
            "approval_required",
            {
                "reason": "eligibility_error",
                "error": "gate boom",
                "price_context_message": _PRICE_CONTEXT_MESSAGE,
            },
        )
    ]
    fallbacks = _unrecorded_revalidation_fallbacks(
        outcomes=outcomes,
        decisions=[],
        policy_version="test-policy",
        pending_count=1,
    )

    assert len(fallbacks) == 1
    [attempt] = project_auto_approve_rejections(_stored_source_asof(fallbacks))
    inputs = attempt["rungs"][0]["inputs"]
    assert attempt["rungs"][0]["reason_code"] == "eligibility_error"
    assert inputs["eligibility_error"] is True
    assert inputs["price_context_message"] == _PRICE_CONTEXT_MESSAGE


def test_fallback_row_without_preview_message_stays_unchanged():
    outcomes = [
        RungOutcome(
            0,
            "approval_required",
            {"reason": "eligibility_error", "error": "gate boom"},
        )
    ]
    fallbacks = _unrecorded_revalidation_fallbacks(
        outcomes=outcomes,
        decisions=[],
        policy_version="test-policy",
        pending_count=1,
    )
    [attempt] = project_auto_approve_rejections(_stored_source_asof(fallbacks))
    assert "price_context_message" not in attempt["rungs"][0]["inputs"]


@pytest.mark.asyncio
async def test_gate_exception_outcome_detail_carries_preview_message():
    """``_apply_eligibility_gate`` keeps the diagnostic when the gate raises."""

    class _Service:
        def __init__(self):
            self.transitions = []

        async def transition_rung(self, proposal_id, rung_index, new_state):
            self.transitions.append((proposal_id, rung_index, new_state))

    async def _broken_gate(**kwargs):
        raise RuntimeError("boom")

    outcome = await _apply_eligibility_gate(
        service=_Service(),
        group=_group(proposal_id=uuid.uuid4()),
        rung=_rung(),
        preview={"success": True, "price_context_message": _PRICE_CONTEXT_MESSAGE},
        now=datetime.now(UTC),
        eligibility_gate=_broken_gate,
    )

    assert outcome is not None
    assert outcome.result == "approval_required"
    assert outcome.detail["reason"] == "eligibility_error"
    assert outcome.detail["price_context_message"] == _PRICE_CONTEXT_MESSAGE


@pytest.mark.asyncio
async def test_gate_exception_without_preview_message_stays_clean():
    class _Service:
        async def transition_rung(self, proposal_id, rung_index, new_state):
            return None

    async def _broken_gate(**kwargs):
        raise RuntimeError("boom")

    outcome = await _apply_eligibility_gate(
        service=_Service(),
        group=_group(proposal_id=uuid.uuid4()),
        rung=_rung(),
        preview={"success": True},
        now=datetime.now(UTC),
        eligibility_gate=_broken_gate,
    )

    assert outcome.detail["reason"] == "eligibility_error"
    assert "price_context_message" not in outcome.detail


@pytest.mark.asyncio
async def test_record_auto_approve_rejections_persists_message_in_jsonb(
    db_session,
):
    """Service-level: the durable source_asof row holds the bounded message."""
    service = OrderProposalsService(db_session)
    group = await service.create_proposal(
        symbol="035720",
        market="equity_kr",
        account_mode="toss_live",
        broker_account_id="acct-1",
        side="buy",
        order_type="limit",
        proposer="price-context-fixture",
        thesis="1053 evidence",
        rungs=[RungInput(0, "buy", Decimal("2"), Decimal("97000"), None)],
    )
    decision = _decide_price_missing(
        {"success": True, "price_context_message": _PRICE_CONTEXT_MESSAGE}
    )

    await service.record_auto_approve_rejections(
        group.proposal_id,
        decisions=[_flatten_decision(decision)],
        now=datetime(2026, 9, 30, 9, 13, tzinfo=UTC),
    )
    await db_session.commit()

    stored_group, _rungs = await service.get_proposal(group.proposal_id)
    rungs = stored_group.source_asof["auto_approve_rejections"][0]["rungs"]
    assert rungs[0]["reason_code"] == "price_or_quantity_missing"
    assert rungs[0]["inputs"]["price_context_message"] == _PRICE_CONTEXT_MESSAGE


@pytest.mark.asyncio
async def test_i23_mandate_dispatch_uses_human_card_without_revalidation(monkeypatch):
    from unittest.mock import MagicMock

    from app.services.order_proposals import dispatch

    now = datetime.now(UTC)
    group = _group(
        symbol="005930",
        account_mode="kiwoom_mock",
        mandate_plan_id=42,
        mandate_tranche_index=1,
        sleeve_id=1,
        side="buy",
    )
    rung = _rung(state="pending_approval")
    session = MagicMock()
    session.__aenter__.return_value = session
    session.commit = AsyncMock()
    service = AsyncMock()
    service.get_proposal.return_value = (group, [rung])
    mandate = MagicMock()
    mandate.sleeve.id = 1
    monkeypatch.setattr(dispatch.settings, "ORDER_PROPOSALS_AUTO_APPROVE", True)
    monkeypatch.setattr(dispatch, "OrderProposalsService", lambda _: service)
    monkeypatch.setattr(dispatch, "limits_for_market", lambda _: _EXPANDED)
    monkeypatch.setattr(
        dispatch,
        "evaluate_approval_window_boundary",
        AsyncMock(return_value=SimpleNamespace(allowed=True, observed_at=now)),
    )
    monkeypatch.setattr(
        dispatch,
        "evaluate_sleeve_for_dispatch",
        AsyncMock(return_value=SimpleNamespace(allowed=True)),
    )
    monkeypatch.setattr(
        dispatch.proposal_gate, "lock_plan_proposal", AsyncMock(return_value=mandate)
    )
    monkeypatch.setattr(
        dispatch.proposal_gate,
        "check_dispatch",
        AsyncMock(return_value=("mandate_switch_off", {})),
    )
    card = AsyncMock()
    monkeypatch.setattr(dispatch, "send_proposal_for_approval", card)
    revalidate = AsyncMock(side_effect=AssertionError("unexpected revalidation"))

    result = await dispatch.dispatch_proposal(
        uuid.uuid4(),
        notifier=MagicMock(),
        now=now,
        service_factory=lambda: session,
        revalidate_fn=revalidate,
    )

    assert result is card.return_value
    revalidate.assert_not_called()
    card.assert_awaited_once()
    service.record_auto_approval.assert_not_called()
    decisions = service.record_auto_approve_rejections.await_args.kwargs["decisions"]
    assert [decision["reason"] for decision in decisions] == [
        "mandate_not_eligible",
        "mandate_switch_off",
    ]


@pytest.mark.asyncio
async def test_mandate_create_binds_plan_and_appends_events(monkeypatch):
    from app.services.mandate import proposal_gate
    from app.services.mandate.fold import PlanState
    from app.services.order_proposals import service as service_module

    now = datetime(2026, 11, 20, 1, tzinfo=UTC)
    session = AsyncMock()
    service = OrderProposalsService(session)
    repository = AsyncMock()
    service._repo = repository
    monkeypatch.setattr(service, "_validate_sleeve_binding", AsyncMock())
    monkeypatch.setattr(service, "_validate_exit_binding", AsyncMock())
    monkeypatch.setattr(service_module, "record_proposal_decision", AsyncMock())
    monkeypatch.setattr(
        service_module.settings, "MANDATE_PLAN_PROPOSAL_ACCOUNT_MODES", "kiwoom_mock"
    )
    state = PlanState(authority="approved", effective_session=now.date())
    context = proposal_gate.PlanProposalContext(
        plan=SimpleNamespace(
            symbol="005930",
            account_ref="ref",
            scope_account_refs=["ref"],
            thesis="plan thesis",
            planned_amount=Decimal(100),
            adopted_amount=Decimal(0),
        ),
        sleeve=SimpleNamespace(id=1, market="equity_kr", account_mode="kiwoom_mock"),
        state=state,
        terms=SimpleNamespace(account_ref="ref", entry_max_premium_bps=Decimal(0)),
        tranche=SimpleNamespace(tranche_index=1, amount=Decimal(100)),
    )
    monkeypatch.setattr(
        proposal_gate, "lock_plan_proposal", AsyncMock(return_value=context)
    )
    monkeypatch.setattr(
        proposal_gate,
        "load_proposal_quote",
        AsyncMock(
            return_value=proposal_gate.ProposalQuote(
                current_price=Decimal(100),
                best_ask=Decimal(100),
                ask_observed_at=now,
                tick_size=Decimal(1),
            )
        ),
    )
    monkeypatch.setattr(
        proposal_gate,
        "buy_freeze_state",
        AsyncMock(
            return_value=proposal_gate.FreezeVerdict(
                frozen=False,
                reason="fixture",
                evidence={},
                valid_until=now + timedelta(minutes=1),
            )
        ),
    )
    append = AsyncMock()
    monkeypatch.setattr(proposal_gate.store, "append_plan_event", append)

    result = await service.create_proposal(
        symbol="005930",
        market="equity_kr",
        account_mode="kiwoom_mock",
        side="buy",
        order_type="limit",
        proposer="test",
        rungs=[RungInput(0, "buy", Decimal(1), Decimal(90), None)],
        mandate_plan_id=42,
        tranche_index=1,
        decision_price_text="100",
        now=now,
    )

    assert result is repository.insert_group.return_value
    inserted = repository.insert_group.await_args.kwargs
    assert (inserted["mandate_plan_id"], inserted["mandate_tranche_index"]) == (42, 1)
    assert (
        inserted["sleeve_id"],
        inserted["broker_account_id"],
        inserted["thesis"],
    ) == (1, "ref", "plan thesis")
    assert [call.kwargs["event"] for call in append.await_args_list] == [
        "tranche_armed",
        "tranche_proposed",
    ]
    assert append.await_args.kwargs["proposal_id"] == inserted["proposal_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("auto_dispatch", [True, False])
async def test_t4c_no_live_account_gets_a_plan_bound_proposal(
    monkeypatch, auto_dispatch
):
    """T4c opens the Kiwoom mock account only (live opening is follow-up hk 5696): a live
    account is refused whatever the settings say (refusal only)."""
    from app.services.mandate import proposal_gate
    from app.services.order_proposals import service as service_module
    from app.services.order_proposals.errors import OrderProposalError

    monkeypatch.setattr(
        service_module.settings,
        "MANDATE_PLAN_PROPOSAL_ACCOUNT_MODES",
        "kis_live,toss_live,kiwoom_mock",
    )
    monkeypatch.setattr(
        service_module.settings, "ORDER_PROPOSALS_AUTO_APPROVE", auto_dispatch
    )
    monkeypatch.setattr(
        proposal_gate,
        "lock_plan_proposal",
        AsyncMock(side_effect=AssertionError("the plan is never reached")),
    )
    service = OrderProposalsService(AsyncMock())
    for account_mode in ("kis_live", "toss_live"):
        with pytest.raises(OrderProposalError, match="mandate_account_not_enabled"):
            await service.create_proposal(
                symbol="005930",
                market="equity_kr",
                account_mode=account_mode,
                side="buy",
                order_type="limit",
                proposer="test",
                rungs=[RungInput(0, "buy", Decimal(1), Decimal(90), None)],
                mandate_plan_id=42,
                tranche_index=1,
                now=datetime(2026, 11, 20, 1, tzinfo=UTC),
            )


@pytest.mark.unit
def test_profit_gate_uses_proven_lot_cost_and_preserves_account_display():
    from app.services.order_proposals.auto_approve import classify_sell_profit

    preview = {"avg_buy_price": "12500", "realized_pnl": "-3200"}
    kwargs = {
        "limit_price": Decimal("10900"),
        "quantity": Decimal("2"),
        "limits": _LIMITS,
    }
    assert classify_sell_profit(preview=preview, **kwargs).verdict == "not_profitable"
    eligible = classify_sell_profit(
        preview={**preview, "attributed_sell_unit_cost": "10002.5"}, **kwargs
    )
    assert eligible.verdict == "take_profit"
    assert eligible.details["avg_buy_price"] == "12500"
