"""Resting-class auto-approval eligibility policy (ROB-871, §40차).

This module is deliberately pure: it classifies one freshly previewed rung
and never reads the database or calls a broker. The dispatch/revalidation
boundary supplies the account's same-day cumulative auto-approved notional.

Two classifications live here, selected by ``AutoApproveLimits.mode``
(``settings.ORDER_PROPOSALS_AUTO_APPROVE_MODE``, default ``"off"``):

``off``
    ROB-871 as shipped: a rung must rest at least ``min_distance_pct`` away
    from the market on either side.

``expanded`` (§40차)
    Auto-approve, veto afterwards:
      1. buy rungs (their envelope / sizing / funding gates ran at create time), and
      2. profit-take sells whose expected realized P&L at the limit price is
         strictly positive *after* round-trip costs.
    Everything else goes to a human, fail-closed:
      * ``loss_cut`` exit intent (or any other exit intent),
      * expected realized P&L <= 0 -- exactly zero is not "> 0",
      * the ±``breakeven_band_pct`` break-even band around avg cost, whatever
        the sign of the P&L,
      * a ``policy_deviation`` tag anywhere on the proposal,
      * anything that cannot be classified from the fresh preview.

    ``expanded`` drops ``min_distance_pct`` but normally still requires the
    rung to rest: a marketable order can fill before the operator sees the
    card, which would make the veto button (§40차 safety invariant ①) a lie.
    §156차's operator-approved exception is deliberately narrower than a
    general marketable-order release: only a *limit sell* whose fresh broker
    preview proves ``classify_sell_profit(...)=take_profit`` may be
    marketable. A buy must still price strictly below the market, and every
    loss, break-even-band, or unclassifiable sell still goes to a human. This
    makes the veto post-hoc for that proven profit-take sell only; see
    docs/runbooks/order-proposal-auto-approve-expand.md §3.

    The per-order and daily caps remain hard gates.  For that one marketable
    profit-take sell, both caps use ``max(limit_price, current_price) ×
    quantity`` so an executable price above the limit cannot understate the
    amount that automation is allowed to submit.  Every other rung keeps the
    established ``limit_price × quantity`` cap basis.

§141차 -- ``replace`` / ``cancel``
    Until §141차 this classifier rejected every non-``place`` action outright
    (``action_not_place``), so a cancel or a replace always cost the operator a
    Telegram tap no matter how ordinary it was. That exclusion is gone; the
    gates it stood in front of are not:

    * ``replace`` is classified as what it actually is -- a brand-new limit
      rung -- and runs the *entire* ``place`` stack: order type, exit intent,
      veto-capable account/market, approval-required tags, fresh preview,
      per-order and daily caps, marketability, and (for sells) the break-even
      band + round-trip-cost profit proof. §156's sole marketable exception is
      the same proven-profit limit sell; nothing else is skipped or loosened
      because the rung happens to replace an existing order.
    * ``cancel`` places no order, so the amount/marketability gates have no
      subject. It is cleared on target-ownership evidence plus the same
      loss-cut, account, tag and thesis gates, and consumes zero daily budget.

    Both additionally require the cancel/replace target evidence to be present
    and self-consistent (``target_evidence_missing``). An action outside
    ``{place, replace, cancel}`` still fails closed (``action_not_supported``).

§163차/§170차 -- the cash-parking allowlist
    ``SGOV``/``BIL`` on ``kis_live`` / ``equity_us`` and ``459580`` on
    ``kis_live`` / ``equity_kr`` get two changes, and exactly two:

    1. the marketability rule is released on the buy side (the only
       marketable-*buy* release that exists anywhere), and
    2. 🔴 the per-order cap is **RAISED, not removed**. §106차's "maximum loss
       of one automation error" boundary keeps its shape: the per-order check
       still runs on every parking rung, against its immutable scope's
       native-currency cap rather than the ordinary ``per_order_cap``.

    A second native-currency boundary sits behind that one, measured on every
    parking buy against the account's cumulative parking exposure -- the
    broker balance PLUS the durable same-day record of
    already-auto-approved parking buys, because the balance alone cannot see
    an accepted-but-unfilled order. It fails closed whenever either half
    cannot be read. It is the second line, never the only one: its measurement
    has known residual gaps (runbook §8.7), and the per-order cap above is
    what keeps each of them bounded per order.

    §S170 additionally excludes an explicitly enabled parking scope from the
    shared daily-cap decision and contribution sum, on **both** sides. The
    exclusion is available only in ``expanded`` mode and only through the same
    exact scope predicate. The per-order and cumulative parking caps remain
    unchanged. Loss-cut/exit intent, the ``policy_deviation`` tag scan, the
    veto-capable account/market allowlist, the veto thesis requirement, and
    every ``off``-mode verdict remain identical for a parking rung and every
    other rung. Task 817 separately exempts proposal-bound parking limit sells
    from the sell profit proof while retaining the other gates. See
    ``parking_allowlist`` for closed constants and ``parking_exposure`` for
    measurement provenance.

ROB-1460 -- mechanical loss-cut
    A ``loss_cut`` stays a human's call unless dispatch supplies the durable
    decision row the mechanical job wrote for this exact proposal, and the
    switch, market and account allowlists, confirmed thresholds, ``expanded``
    mode and regular session all hold. The per-order cap, daily cap, tag scan,
    veto-capable account/market allowlist, limit-order rule, fresh preview and
    veto thesis still run. A refusal goes to the ordinary card.

§177차 -- ``buy.underwater_support_net``
    The averaging-down tier registered by §177차 is auto-approvable through
    the rules already written above, and this classifier is NOT taught to
    recognise it. That is the point: the tier's support band is [-12%, -3%],
    so a rung that satisfies it is a resting limit buy priced at least
    ``min_distance_pct`` (3%) below the market, which is precisely what
    ``off`` mode already admits. No branch, tier name, strategy string, or
    session self-declaration is an input here, and none is added.

    Nothing else changes for such a rung. The per-order cap (KR 2,000,000 /
    US 1,500), the daily cap, the ``policy_deviation`` tag scan, the
    veto-capable account/market allowlist, the limit-order requirement and
    the fresh-preview requirement all still run, and an over-cap add is
    rejected as ``per_order_cap_exceeded`` and goes to a human card exactly
    as any other over-cap order does. §177차 raises no cap.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from app.core.config import settings
from app.core.portfolio_links import build_position_detail_url
from app.services.mechanical_loss_cut.gate import (
    MechanicalLossCutBinding,
    binding_refusal,
    price_refusal,
)
from app.services.order_proposals.approval_message import (
    _build_order_core_metrics,
    _escape_inline_code,
    _escape_markdown,
    _format_datetime,
    _format_symbol_label,
    build_callback_data,
)
from app.services.order_proposals.auto_approve_audit import (
    AUTO_APPROVE_REJECTIONS_KEY,
)
from app.services.order_proposals.auto_approve_price_fallback import (
    PRICE_FALLBACK_FAILURE_REASONS,
    PRICE_SOURCE_KIS_QUOTE_FALLBACK,
    PRICE_SOURCE_TOSS_PREVIEW,
    PriceFallback,
    preview_current_price_absent,
)
from app.services.order_proposals.cash_funding_exemption import (
    CASH_FUNDING_EXIT_INTENT,
    parse_funding_target,
    resolve_cash_funding_exemption,
)
from app.services.order_proposals.dispatch_contract import (
    ApprovalCardKind,
    DispatchBinding,
)
from app.services.order_proposals.parking_allowlist import (
    ParkingExposure,
    canonical_eligibility_symbol,
    is_parking_daily_cap_exempt,
    parking_scope,
)
from app.services.order_proposals.parking_sell_exemption import (
    explicit_account_matches,
    kr_regular_session_open,
)
from app.services.trading_policy_service import load_trading_policy, policy_content_hash

_POLICY_MARKET = {
    "equity_kr": "kr",
    "equity_us": "us",
    "crypto": "crypto",
}

# Account/market combinations whose auto-veto Telegram button can actually
# cancel the just-submitted order (see telegram_callback._handle_auto_veto ->
# cancel_auto_submitted_rungs -> cancel_target_order). Deliberately NOT
# broker_gateway.SUPPORTED_TARGET_ACTIONS: that set also gates
# order_proposal_create's cancel/replace target-action support (ROB-972 added
# toss_live there for that purpose only). "Can a human-created replace/cancel
# proposal target this broker order" and "is this account mode eligible to
# skip the Telegram click entirely via auto-approve" are different questions
# -- widening one must never silently widen the other.
_VETO_CAPABLE_ACCOUNT_MARKETS = frozenset(
    {
        ("kis_live", "equity_kr"),
        ("kis_live", "equity_us"),
        ("upbit", "crypto"),
        # TOSS-AUTO-FULL: this membership is *not* sufficient by itself.
        # ``_is_veto_capable_account_market`` keeps both Toss surfaces
        # default-disabled behind the independently armed setting below.
        ("toss_live", "equity_kr"),
        ("toss_live", "equity_us"),
    }
)

_TOSS_LIVE_VETO_ACCOUNT_MARKETS = frozenset(
    {
        ("toss_live", "equity_kr"),
        ("toss_live", "equity_us"),
    }
)

# §141차: cancel/replace are auto-approve candidates, not a categorically
# excluded class. `place` and `replace` share the whole amount/marketability
# gate stack (a replace *is* a new limit rung, with only §156's proven-profit
# marketable-sell exception); `cancel` reduces exposure and is gated on
# ownership evidence + the tag scan instead. Anything outside this vocabulary
# is rejected -- widening it is a deliberate act, never a default.
# Doubles as the audit vocabulary: an action not in here renders as
# "unrecognized" rather than leaking a proposer-supplied string into the ledger.
_SUPPORTED_ACTIONS = frozenset({"place", "replace", "cancel"})

# §156차: only ``policy_deviation`` is an approval blocker. The scanner stays
# deliberately over-inclusive -- it walks every free-text and JSON field a
# proposer can write to and matches the bare token anywhere inside, including
# JSON keys. That exact behavior continues to protect ``policy_deviation``;
# changing it to value-only matching would be a further, unauthorized
# relaxation. ``table_disagreement`` remains in the separate audit retention
# vocabulary so existing and future session records keep their evidence, but
# it is not an eligibility veto.
_APPROVAL_REQUIRED_TAGS = frozenset({"policy_deviation"})
_TAG_SCAN_FIELDS = (
    "rationale",
    "source_asof",
    "lot_context",
    "thesis",
    "strategy",
    "exit_reason",
    "void_reason",
)
_TAG_PATH_KEY_ALLOWLIST = frozenset(
    {
        "context",
        "decision",
        "flags",
        "labels",
        "metadata",
        "notes",
        "reason",
        "review",
        "tag",
        "tags",
    }
)
_MAX_TAG_MATCHES = 24

# Both-leg cost floor in basis points, per market. NOT measured rates: the two
# veto-capable ledgers (review.kis_live_order_ledger, review.live_order_ledger)
# carry no commission/tax columns, so this repo holds no realized fee evidence
# for kis_live or upbit to derive one from. Until it does, these are the
# conservative maximum of the rates the repo already declares -- see the
# provenance comment on `order_proposals.auto_approve.round_trip_cost_bps` in
# config/trading_policy.yaml. The policy value is raised to this floor, so an
# operator edit can only ever narrow the profit-take test, never widen it.
_ROUND_TRIP_COST_BPS_FLOOR = {
    "equity_kr": Decimal("47.4"),
    "equity_us": Decimal("90"),
    "crypto": Decimal("10"),
}


@dataclass(frozen=True)
class AutoApproveLimits:
    min_distance_pct: Decimal
    per_order_cap: Decimal
    daily_cap: Decimal
    policy_version: str
    # Defaults keep every existing construction site on ROB-871 behaviour.
    # `round_trip_cost_bps` defaults to the widest floor so a limits object
    # built without one still classifies conservatively.
    mode: str = "off"
    breakeven_band_pct: Decimal = Decimal("1")
    round_trip_cost_bps: Decimal = Decimal("90")
    # Audit-only policy provenance. Eligibility deliberately never reads this value.
    # Kept last so legacy positional constructions retain their semantics.
    policy_content_hash: str | None = None


@dataclass(frozen=True)
class AutoApproveDecision:
    eligible: bool
    reason: str
    details: dict[str, Any]


def _decimal(value: Any) -> Decimal | None:
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def _text(value: Decimal) -> str:
    normalized = format(value.normalize(), "f")
    return normalized.rstrip("0").rstrip(".") if "." in normalized else normalized


def _known_value(value: Any, allowed: frozenset[str]) -> str:
    return value if isinstance(value, str) and value in allowed else "unrecognized"


def auto_veto_thesis_summary(group: Any) -> str | None:
    """Return the mandatory, bounded thesis for an auto-veto card.

    A strategy label is not a thesis: accepting it as a fallback would turn a
    missing reason into a seemingly complete cancellation card.  The caller
    must route the proposal to ordinary human approval whenever this returns
    ``None``.
    """
    thesis = getattr(group, "thesis", None)
    if not isinstance(thesis, str):
        return None
    normalized = " ".join(thesis.split())
    if not normalized:
        return None
    return normalized[:119] + "…" if len(normalized) > 120 else normalized


def _is_veto_capable_account_market(account_mode: Any, market: Any) -> bool:
    candidate = (account_mode, market)
    if candidate not in _VETO_CAPABLE_ACCOUNT_MARKETS:
        return False
    if candidate in _TOSS_LIVE_VETO_ACCOUNT_MARKETS:
        # The live Toss expansion is explicitly a second gate.  The default is
        # false, including when the master auto-approve gate is switched on.
        return bool(settings.ORDER_PROPOSALS_TOSS_LIVE_VETO_ENABLED)
    return True


def limits_for_market(market: str) -> AutoApproveLimits | None:
    policy_market = _POLICY_MARKET.get(market)
    if policy_market is None:
        return None
    document = load_trading_policy()
    content_hash = policy_content_hash()
    policy = document.order_proposals.auto_approve
    declared_cost = Decimal(str(policy.round_trip_cost_bps[policy_market]))
    return AutoApproveLimits(
        min_distance_pct=Decimal(str(policy.min_distance_pct)),
        per_order_cap=Decimal(str(policy.per_order_cap[policy_market])),
        daily_cap=Decimal(str(policy.daily_cap[policy_market])),
        policy_version=document.version,
        policy_content_hash=content_hash,
        mode=str(settings.ORDER_PROPOSALS_AUTO_APPROVE_MODE),
        breakeven_band_pct=Decimal(str(policy.breakeven_band_pct)),
        # The floor wins whenever the policy is cheaper than it.
        round_trip_cost_bps=max(
            declared_cost,
            _ROUND_TRIP_COST_BPS_FLOOR.get(
                market, max(_ROUND_TRIP_COST_BPS_FLOOR.values())
            ),
        ),
    )


@dataclass(frozen=True)
class _ApprovalRequiredTagScan:
    fields: tuple[tuple[str, Any, str], ...]
    tags: tuple[str, ...]
    failed: bool


def _scan_approval_required_tags(group: Any) -> _ApprovalRequiredTagScan:
    """Scan once so an audit match cannot alter the classification result."""
    fields: list[tuple[str, Any, str]] = []
    try:
        for field in _TAG_SCAN_FIELDS:
            value = getattr(group, field, None)
            if value is None:
                continue
            if field == "source_asof" and isinstance(value, Mapping):
                # This is system-generated audit output, not proposal input.
                # Re-scanning it on a later dispatch would turn its own tag
                # evidence into a new match location and eventually crowd out
                # the original evidence under the match cap.
                value = {
                    key: child
                    for key, child in value.items()
                    if key != AUTO_APPROVE_REJECTIONS_KEY
                }
            fields.append(
                (
                    field,
                    value,
                    value
                    if isinstance(value, str)
                    else json.dumps(value, default=str, ensure_ascii=False),
                )
            )
    except Exception:  # noqa: BLE001 - unreadable metadata is not a clearance
        return _ApprovalRequiredTagScan(
            (), tuple(sorted(_APPROVAL_REQUIRED_TAGS)), True
        )
    haystack = "\n".join(rendered for _, _, rendered in fields).lower()
    return _ApprovalRequiredTagScan(
        tuple(fields),
        tuple(sorted(tag for tag in _APPROVAL_REQUIRED_TAGS if tag in haystack)),
        False,
    )


def find_approval_required_tags(group: Any) -> tuple[str, ...]:
    """Return the §40차 approval-required tags carried anywhere on ``group``.

    Fails closed: if any field resists serialization the proposal is treated
    as carrying every tag, which routes it to a human.
    """
    return _scan_approval_required_tags(group).tags


def _path_for_json_child(path: str, key: Any, index: int) -> str:
    """Keep evidence locatable without exposing arbitrary JSON keys."""
    if isinstance(key, str) and key in _TAG_PATH_KEY_ALLOWLIST:
        return f"{path}.{key}"
    return f"{path}[{index}]"


def _find_text_matches(
    text: str,
    *,
    token: str,
    field: str,
    path: str,
    kind: str,
) -> list[dict[str, Any]]:
    matches: list[dict[str, Any]] = []
    haystack = text.lower()
    start = 0
    while len(matches) < _MAX_TAG_MATCHES:
        found = haystack.find(token, start)
        if found < 0:
            break
        matches.append(
            {
                "token": token,
                "field": field,
                "path": path,
                "kind": kind,
                "char_start": found,
            }
        )
        start = found + len(token)
    return matches


def _find_tag_matches_in_value(
    value: Any,
    *,
    token: str,
    field: str,
    path: str,
    nested: bool,
) -> list[dict[str, Any]]:
    if isinstance(value, str):
        return _find_text_matches(
            value,
            token=token,
            field=field,
            path=path,
            kind="json_value" if nested else "text",
        )
    if isinstance(value, dict):
        matches: list[dict[str, Any]] = []
        for index, (key, child) in enumerate(value.items()):
            child_path = _path_for_json_child(path, key, index)
            if isinstance(key, str):
                matches.extend(
                    _find_text_matches(
                        key,
                        token=token,
                        field=field,
                        path=child_path,
                        kind="json_key",
                    )
                )
            matches.extend(
                _find_tag_matches_in_value(
                    child,
                    token=token,
                    field=field,
                    path=child_path,
                    nested=True,
                )
            )
            if len(matches) >= _MAX_TAG_MATCHES:
                return matches[:_MAX_TAG_MATCHES]
        return matches
    if isinstance(value, (list, tuple)):
        matches = []
        for index, child in enumerate(value):
            matches.extend(
                _find_tag_matches_in_value(
                    child,
                    token=token,
                    field=field,
                    path=f"{path}[{index}]",
                    nested=True,
                )
            )
            if len(matches) >= _MAX_TAG_MATCHES:
                return matches[:_MAX_TAG_MATCHES]
        return matches
    return []


def _scan_unavailable_matches(tags: tuple[str, ...]) -> list[dict[str, Any]]:
    return [
        {
            "token": token,
            "field": "source_asof",
            "path": "$",
            "kind": "scan_unavailable",
            "char_start": 0,
        }
        for token in tags
    ]


def _tag_matches_from_scan(scan: _ApprovalRequiredTagScan) -> list[dict[str, Any]]:
    if not scan.tags:
        return []
    if scan.failed:
        return _scan_unavailable_matches(scan.tags)

    try:
        matches: list[dict[str, Any]] = []
        for token in scan.tags:
            for field, value, rendered in scan.fields:
                locations = _find_tag_matches_in_value(
                    value, token=token, field=field, path="$", nested=False
                )
                if not locations and token in rendered.lower():
                    locations = _find_text_matches(
                        rendered,
                        token=token,
                        field=field,
                        path="$",
                        kind="serialized",
                    )
                matches.extend(locations)
                if len(matches) >= _MAX_TAG_MATCHES:
                    return matches[:_MAX_TAG_MATCHES]
        return matches
    except Exception:  # noqa: BLE001 - audit evidence must not clear a veto
        return _scan_unavailable_matches(scan.tags)


def find_approval_required_tag_matches(group: Any) -> list[dict[str, Any]]:
    """Return only token + structural location, never the matched free text."""
    return _tag_matches_from_scan(_scan_approval_required_tags(group))


def _classify_target_evidence(group: Any) -> str | None:
    """Return why a cancel/replace target is unusable, or ``None`` if it is.

    Pure and deliberately narrow. The authoritative "is this order mine"
    answer comes from ``revalidation._validate_target_action``, which reads the
    order back from this account's own broker history and diffs it against the
    approved snapshot -- both of those run before this classifier is consulted.
    What this adds is that the classifier itself refuses to clear a target
    action whose evidence is absent or internally inconsistent, so a future
    caller that forgets the broker-side check cannot auto-approve a cancel or
    replace pointed at an order this proposal never proved it owns.
    """
    target_id = getattr(group, "target_broker_order_id", None)
    if not isinstance(target_id, str) or not target_id.strip():
        return "order_id_missing"
    source_asof = getattr(group, "source_asof", None)
    if not isinstance(source_asof, Mapping):
        return "snapshot_missing"
    snapshot = source_asof.get("target_order_snapshot")
    if not isinstance(snapshot, Mapping) or not snapshot:
        return "snapshot_missing"
    snapshot_id = snapshot.get("broker_order_id")
    if not isinstance(snapshot_id, str) or snapshot_id.strip() != target_id.strip():
        return "snapshot_mismatch"
    return None


@dataclass(frozen=True)
class SellProfitVerdict:
    """Fee-netted profit-take classification for one sell rung (§40차 ②)."""

    verdict: str  # take_profit | breakeven_band | not_profitable | unclassifiable
    details: dict[str, str]


def classify_sell_profit(
    *,
    limit_price: Decimal,
    quantity: Decimal,
    preview: dict[str, Any],
    limits: AutoApproveLimits,
) -> SellProfitVerdict:
    """Decide whether a sell is a *proven* profit-take, failing closed.

    Order matters: the break-even band is checked before the P&L sign, because
    §40차 sends the band to a human "whatever the sign" -- a sell 0.5% above
    avg cost is inside the band even though its gross P&L is positive.
    """
    avg_buy_price = _decimal(preview.get("avg_buy_price"))
    attributed = _decimal(preview.get("attributed_sell_unit_cost"))
    cost_basis = avg_buy_price if attributed is None else attributed
    if cost_basis is None or cost_basis <= 0:
        # No cost basis => no P&L => no classification. The avg*1.01 preview
        # guard fails open on unknown cost basis (order_validation), so a
        # passing preview is not evidence of profit here.
        return SellProfitVerdict("unclassifiable", {"avg_buy_price": "unavailable"})

    band = cost_basis * limits.breakeven_band_pct / Decimal("100")
    distance_from_avg = limit_price - cost_basis
    base = {
        "avg_buy_price": _text(avg_buy_price)
        if avg_buy_price is not None
        else "unavailable",
        "breakeven_band_pct": _text(limits.breakeven_band_pct),
        "round_trip_cost_bps": _text(limits.round_trip_cost_bps),
    }
    if attributed is not None:
        base["attributed_sell_unit_cost"] = _text(attributed)
    if abs(distance_from_avg) <= band:
        return SellProfitVerdict(
            "breakeven_band",
            {**base, "distance_from_avg": _text(distance_from_avg)},
        )

    # Charge the whole round trip against the larger of the two legs. Both legs
    # are charged at the same rate rather than split, which overstates the cost
    # -- the direction that narrows the profit-take test.
    cost = (
        max(limit_price, cost_basis)
        * quantity
        * limits.round_trip_cost_bps
        / Decimal("10000")
    )
    gross = distance_from_avg * quantity
    # The preview computes its own gross P&L from the same avg cost. If it is
    # more pessimistic than ours, believe it.
    preview_gross = _decimal(preview.get("realized_pnl"))
    if attributed is None and preview_gross is not None:
        gross = min(gross, preview_gross)
    net = gross - cost
    details = {
        **base,
        "gross_pnl": _text(gross),
        "round_trip_cost": _text(cost),
        "net_pnl": _text(net),
    }
    # Strictly greater than zero: exactly break-even is not a profit.
    return SellProfitVerdict("take_profit" if net > 0 else "not_profitable", details)


def evaluate_auto_approve_eligibility(
    *,
    group: Any,
    rung: Any,
    preview: dict[str, Any],
    limits: AutoApproveLimits,
    daily_notional: Decimal,
    parking_exposure: ParkingExposure | None = None,
    cash_funding_shortfall: Decimal | None = None,
    cash_funding_cumulative_notional: Decimal | None = None,
    now: datetime | None = None,
    price_fallback: PriceFallback | None = None,
    mechanical_binding: MechanicalLossCutBinding | None = None,
) -> AutoApproveDecision:
    """Classify a rung using the fresh submit-time preview, failing closed.

    ``mechanical_binding`` (ROB-1460) is the durable decision row dispatch read
    for this proposal. It defaults to ``None``, which keeps every ``loss_cut`` on
    the human card. A proposal's own strategy label or ``source_asof`` is never
    an input.

    ``parking_exposure`` is the §163차 cumulative parking exposure on this
    account: broker-held market value plus the durable same-day record of
    already-auto-approved parking buys (see ``parking_exposure``). It defaults
    to ``None``, which is the fail-closed value: a caller that does not supply
    it cannot obtain the parking treatment, and every non-parking rung is
    unaffected either way.

    ``cash_funding_shortfall`` and ``cash_funding_cumulative_notional`` are
    stateful readings owned by dispatch.  They intentionally default to
    ``None``: a caller that cannot measure either is demoted to the human
    approval card rather than inheriting the exception.

    ``price_fallback`` (#1067) is consulted only for a ``toss_live`` rung whose
    preview omitted ``current_price`` or sent it null/blank. It substitutes the
    *input*; every gate below runs unchanged on it, so it can never produce a
    looser decision than the same price arriving in the preview. It is
    ignored whenever the preview carries a price, and for every other
    account mode.
    """

    base = {"policy_version": limits.policy_version}
    # #1053: the Toss preview's own diagnostic for *why* a field came back
    # empty (e.g. a transient client.prices failure that emptied
    # current_price). It is evidence, never a gate input: reject() copies the
    # string into decision details so the bounded audit projector can store it
    # next to the rung record. Non-string/malformed values are dropped here.
    price_context_message = (
        preview.get("price_context_message") if isinstance(preview, dict) else None
    )
    if not isinstance(price_context_message, str) or not price_context_message.strip():
        price_context_message = None

    def reject(reason: str, **details: Any) -> AutoApproveDecision:
        if price_context_message is not None:
            details["price_context_message"] = price_context_message
        return AutoApproveDecision(False, reason, {**base, **details})

    if getattr(group, "mandate_plan_id", None) is not None:
        return reject("mandate_not_eligible")

    mode = limits.mode
    if mode not in ("off", "expanded"):
        # An unrecognised mode is not a licence to submit.
        return reject("unknown_auto_approve_mode", mode="unrecognized")
    base["mode"] = mode

    action = getattr(group, "action", None) or "place"
    if action not in _SUPPORTED_ACTIONS:
        # §141차 removed the categorical `action_not_place` rejection, NOT the
        # fail-closed default: an action this classifier has never been taught
        # to gate is still a human's call.
        return reject(
            "action_not_supported",
            action=_known_value(action, _SUPPORTED_ACTIONS),
        )
    base["action"] = action
    if action in ("replace", "cancel"):
        # Ownership is proven at the broker by `_validate_target_action`, which
        # fetches this order id from *this account's* order history and compares
        # it to the approved snapshot before the gate runs. That check cannot
        # live here (this module is pure), so the pure invariant asserted here
        # is that the evidence the broker check consumes actually exists and is
        # self-consistent -- a proposal that reached this classifier without it
        # must never be auto-approved.
        target_outcome = _classify_target_evidence(group)
        if target_outcome is not None:
            return reject("target_evidence_missing", target_evidence=target_outcome)
    if action != "cancel":
        # A cancel places no order, so it has no order type to constrain.
        order_type = getattr(group, "order_type", None)
        if order_type != "limit":
            return reject(
                "order_type_not_limit",
                order_type=_known_value(order_type, frozenset({"limit", "market"})),
            )
    exit_intent = getattr(group, "exit_intent", None)
    mechanical_active = False
    if exit_intent == "loss_cut":
        # §40차: a loss cut is always a human's call. Kept as its own reason so
        # the audit row says why, and so a future exit-intent vocabulary cannot
        # dilute this branch. ROB-1460's only release is a decision row the
        # mechanical job wrote for this proposal, behind its own default-off
        # switch, market and account allowlists.
        if mechanical_binding is None:
            return reject("loss_cut_intent", exit_intent_present=True)
        refusal = binding_refusal(
            group=group,
            rung=rung,
            binding=mechanical_binding,
            mode=mode,
            now=now,
        )
        if refusal is not None:
            return reject("mechanical_loss_cut_refused", mechanical_refusal=refusal)
        mechanical_active = True
    cash_funding_requested = exit_intent == CASH_FUNDING_EXIT_INTENT
    if exit_intent is not None and not cash_funding_requested and not mechanical_active:
        return reject("exit_intent_present", exit_intent_present=True)
    account_mode = getattr(group, "account_mode", None)
    market = getattr(group, "market", None)
    if not _is_veto_capable_account_market(
        account_mode,
        market,
    ):
        return reject(
            "account_not_veto_capable",
            account_mode=_known_value(
                account_mode,
                frozenset(
                    {"kis_live", "kis_mock", "toss_live", "upbit", "db_simulated"}
                ),
            ),
            market=_known_value(
                market,
                frozenset({"equity_kr", "equity_us", "crypto", "forex", "index"}),
            ),
        )
    # Applied in both modes: this can only ever reject.
    tag_scan = _scan_approval_required_tags(group)
    tags = tag_scan.tags
    if tags:
        return reject(
            "approval_required_tag",
            tags=",".join(tags),
            tag_matches=_tag_matches_from_scan(tag_scan),
        )
    if action == "cancel":
        # §141차 ③: a cancel only ever *reduces* exposure, so the amount gates
        # (per-order cap, daily cap, min-distance, marketability, break-even
        # band, round-trip cost) have nothing to price. Everything that can
        # still reject a cancel has already run above: mode, supported action,
        # target evidence, loss-cut/exit intent, veto-capable account/market,
        # and the approval-required tag scan. The remaining requirement is the
        # card's own renderability.
        if auto_veto_thesis_summary(group) is None:
            return reject("thesis_required_for_veto_card", thesis_present=False)
        return AutoApproveDecision(
            True,
            "eligible",
            {
                **base,
                # A cancel consumes no daily budget. Reporting the unchanged
                # running total (rather than omitting the key) keeps the
                # dispatch accumulator and the cap-observation projection on
                # their existing contract while recording a truthful zero.
                "notional": "0",
                "daily_notional_before": _text(daily_notional),
                "daily_notional_after": _text(daily_notional),
                "per_order_cap": _text(limits.per_order_cap),
                "daily_cap": _text(limits.daily_cap),
                "loss_guard": "not_applicable",
            },
        )
    # §163차 -- cash-parking allowlist. Evaluated only after every gate above
    # has already passed (mode, action, target evidence, order type, exit
    # intent, veto-capable account/market, approval-required tags), so parking
    # can never be a way past one of them. `off` mode never reaches this branch.
    # §S177's distinct cash-funding sell path is resolved below; it uses the
    # same closed scope constants but never turns ordinary off-mode parking
    # orders into an exception.
    expanded = mode == "expanded"
    parking_scope_record = parking_scope(
        symbol=getattr(group, "symbol", None),
        account_mode=account_mode,
        market=market,
    )
    parking = expanded and parking_scope_record is not None
    parking_sell = (
        parking
        and action == "place"
        and getattr(rung, "side", None) == "sell"
        and not cash_funding_requested
    )
    if parking_sell:
        if not explicit_account_matches(
            account_mode, getattr(group, "broker_account_id", None)
        ):
            return reject("parking_sell_account_identity_unavailable")
        if not kr_regular_session_open(market, now):
            return reject("parking_sell_regular_session_required")
    daily_cap_exempt = is_parking_daily_cap_exempt(
        symbol=getattr(group, "symbol", None),
        account_mode=account_mode,
        market=market,
        mode=mode,
    )
    if preview.get("success") is not True:
        return reject(
            "preview_guard_failed",
            preview_success="false" if preview.get("success") is False else "invalid",
        )
    if parking_sell and preview.get("parking_sell_exempt") is not True:
        return reject("parking_sell_preview_binding_missing")

    current_price = _decimal(preview.get("current_price"))
    price_fallback_details: dict[str, str] = {}
    if account_mode == "toss_live":
        # #1067: record which price every gate below ran on. The fallback is
        # read only when the preview has no price at all; a present value --
        # even a malformed one -- is used (or rejected) exactly as before.
        if not preview_current_price_absent(preview):
            base["price_source"] = PRICE_SOURCE_TOSS_PREVIEW
        elif price_fallback is not None:
            fallback_price = price_fallback.price
            if (
                price_fallback.failure_reason is None
                and isinstance(fallback_price, Decimal)
                and fallback_price.is_finite()
                and fallback_price > 0
            ):
                current_price = fallback_price
                base["price_source"] = PRICE_SOURCE_KIS_QUOTE_FALLBACK
                base["current_price"] = _text(current_price)
            else:
                price_fallback_details["price_fallback_reason"] = _known_value(
                    price_fallback.failure_reason, PRICE_FALLBACK_FAILURE_REASONS
                )
    limit_price = _decimal(getattr(rung, "limit_price", None))
    quantity = _decimal(getattr(rung, "quantity", None))
    missing_inputs = [
        name
        for name, value in (
            ("current_price", current_price),
            ("limit_price", limit_price),
            ("quantity", quantity),
        )
        if value is None or value <= 0
    ]
    if missing_inputs:
        return reject(
            "price_or_quantity_missing",
            missing_inputs=missing_inputs,
            **price_fallback_details,
        )

    cash_funding_active = False
    cash_funding_details: dict[str, str] = {}
    if cash_funding_requested:
        source_asof = getattr(group, "source_asof", None)
        raw_cash_funding = (
            source_asof.get("cash_funding")
            if isinstance(source_asof, Mapping)
            else None
        )
        raw_target = (
            raw_cash_funding.get("funding_target")
            if isinstance(raw_cash_funding, Mapping)
            else None
        )
        verdict = resolve_cash_funding_exemption(
            exit_intent=exit_intent,
            symbol=getattr(group, "symbol", None),
            account_mode=account_mode,
            market=market,
            side=getattr(rung, "side", None),
            order_type=getattr(group, "order_type", None),
            funding_target=parse_funding_target(raw_target),
            quantity=quantity,
            current_price=current_price,
            measured_shortfall=cash_funding_shortfall,
        )
        if not verdict.exempt:
            # This is a demotion to a human approval card, not a broker-order
            # rejection.  Dispatch records the closed reason for audit.
            return reject(
                "cash_funding_boundary_failed",
                cash_funding_reason=verdict.reason,
                **verdict.details,
            )
        cash_funding_active = True
        cash_funding_details = {
            "cash_funding_reason": verdict.reason,
            "cash_funding_max_quantity": _text(verdict.max_quantity or Decimal("0")),
            "cash_funding_currency": verdict.scope_currency or "",
        }

    # Start with the established booked limit price × quantity, never
    # proposer-supplied advisory notional, so a stale or understated metadata
    # field cannot bypass caps.  §156's one marketable profit-sell exception
    # receives a stricter execution-price adjustment only after its objective
    # profit proof below; keeping this preliminary check preserves the exact
    # existing cap behavior for every other rung.
    notional = limit_price * quantity
    parking_details: dict[str, str] = {}
    # §163차 -- the per-order cap is RAISED for a parking ticker, never removed.
    # §106차's "maximum loss of one automation error" keeps its shape: the check
    # below still runs on every rung, parking included, so a single parking
    # order is bounded at PARKING_PER_ORDER_CAP_USD. That first line is what
    # keeps the residual gaps in the cumulative measurement survivable.
    per_order_cap = limits.per_order_cap
    if parking or cash_funding_active:
        # Meter the *executable* amount (max(limit, current) x quantity), never
        # the possibly-discounted limit: a parking buy is allowed to be
        # marketable, so the limit price is no longer an upper bound on what it
        # can spend. For a resting rung this is identical to or larger than the
        # limit basis, never smaller.
        notional = max(limit_price, current_price) * quantity
        # The selected immutable tuple owns both its native currency and cap;
        # a KRW cap can never be selected for a USD tuple or vice versa.
        assert parking_scope_record is not None
        per_order_cap = parking_scope_record.per_order_cap
        parking_details = {
            "parking_allowlist": canonical_eligibility_symbol(
                getattr(group, "symbol", None)
            )
            or "",
            "per_order_cap_basis": "parking_raised",
            "parking_currency": parking_scope_record.currency,
        }
    if notional > per_order_cap:
        return reject(
            "per_order_cap_exceeded",
            notional=_text(notional),
            per_order_cap=_text(per_order_cap),
            **parking_details,
        )
    if parking_sell:
        # The account-scoped broker meter is also the same-client Toss account
        # identity proof. Its failure must demote a sell to a human card even
        # though a sell does not consume the cumulative buy cap.
        observed = parking_exposure.exposure if parking_exposure is not None else None
        if (
            parking_exposure is None
            or not parking_exposure.available
            or observed is None
            or not observed.is_finite()
            or observed < 0
        ):
            return reject(
                "parking_exposure_unavailable",
                parking_exposure_reason=(
                    "not_supplied"
                    if parking_exposure is None
                    else str(parking_exposure.unavailable_reason or "invalid_exposure")
                ),
                **parking_details,
            )
    if parking and getattr(rung, "side", None) == "buy":
        # SECOND line, behind the per-order cap above: cumulative parking
        # exposure. Only a buy adds exposure; a sell reduces it.
        if parking_exposure is None or not parking_exposure.available:
            return reject(
                "parking_exposure_unavailable",
                parking_exposure_reason=(
                    "not_supplied"
                    if parking_exposure is None
                    else str(parking_exposure.unavailable_reason)
                ),
                **parking_details,
            )
        observed = parking_exposure.exposure
        if observed is None or not observed.is_finite() or observed < 0:
            return reject(
                "parking_exposure_unavailable",
                parking_exposure_reason="invalid_exposure",
                **parking_details,
            )
        parking_after = observed + notional
        parking_details.update(
            parking_exposure_before=_text(observed),
            parking_exposure_after=_text(parking_after),
            parking_cap=_text(parking_scope_record.cumulative_cap),
        )
        if parking_after > parking_scope_record.cumulative_cap:
            return reject("parking_cap_exceeded", **parking_details)
    if cash_funding_active:
        # THIRD §S177 boundary: the per-order check above is still intact, and
        # this separate durable KST-day sum prevents many individually-valid
        # funding sells from silently exceeding the immutable scope cap.
        assert parking_scope_record is not None
        cumulative_before = cash_funding_cumulative_notional
        if (
            cumulative_before is None
            or not cumulative_before.is_finite()
            or cumulative_before < 0
        ):
            return reject(
                "cash_funding_cumulative_cap_exceeded",
                cash_funding_cumulative_reason="unmeasured",
                **cash_funding_details,
            )
        cumulative_after = cumulative_before + notional
        cash_funding_details.update(
            cash_funding_cumulative_before=_text(cumulative_before),
            cash_funding_cumulative_after=_text(cumulative_after),
            cash_funding_cumulative_cap=_text(parking_scope_record.cumulative_cap),
        )
        if cumulative_after > parking_scope_record.cumulative_cap:
            return reject(
                "cash_funding_cumulative_cap_exceeded",
                **cash_funding_details,
            )
    # §S170: daily-cap exclusion is scoped by the exact same strict parking
    # tuple as the marketability/per-order treatment, plus `expanded` mode.
    # It applies to both parking buys and sells. Its contribution is zero, so
    # this rung neither trips the shared breaker nor consumes budget for a
    # later ordinary order. Every non-parking and off-mode rung is unchanged.
    daily_after = daily_notional + (Decimal("0") if daily_cap_exempt else notional)
    if not daily_cap_exempt and daily_after > limits.daily_cap:
        return reject(
            "daily_cap_exceeded",
            daily_notional_after=_text(daily_after),
            daily_cap=_text(limits.daily_cap),
        )

    side = getattr(rung, "side", None)
    if side not in ("buy", "sell"):
        return reject(
            "side_not_supported",
            side=_known_value(side, frozenset({"buy", "sell"})),
        )

    # `expanded` drops the min_distance_pct floor. A buy at or above the market
    # can fill before the operator sees the veto card, so it remains rejected.
    # A sell at or below it is equally marketable, but §156차 permits that one
    # risk only after the fresh broker preview proves a fee-netted take-profit.
    # That sell can fill before the veto card is visible; do not generalize this
    # exception to buys or to any other sell classification. `off` keeps
    # ROB-871's non-strict distance boundary, so it cannot inherit this release.
    #
    # §163차/§170차 add the ONLY marketable-buy releases there are: cash-parking
    # allowlist tickers on their exact kis_live market tuples. It is scoped by
    # `parking`, which is false in `off` mode and false for every other symbol,
    # account mode and market -- so no other buy inherits it either.
    min_fraction = (
        Decimal("0") if expanded else limits.min_distance_pct / Decimal("100")
    )
    profit_details: dict[str, str] = {}
    if side == "buy":
        threshold = current_price * (Decimal("1") - min_fraction)
        distance_pct = (current_price - limit_price) / current_price * Decimal("100")
        marketable_buy = (
            (limit_price >= threshold) if expanded else (limit_price > threshold)
        )
        if marketable_buy and parking:
            # §163차's sole buy-side release: a parking ticker may price at the
            # market. Recorded so the durable eligibility projection names the
            # one path on which a *buy* fill can precede the veto card.
            parking_details["marketability"] = "parking_allowlist_marketable"
            marketable_buy = False
        if marketable_buy:
            return reject(
                "marketable_not_resting" if expanded else "distance_below_minimum",
                current_price=_text(current_price),
                limit_price=_text(limit_price),
                quantity=_text(quantity),
                threshold=_text(threshold),
                distance_pct=_text(distance_pct),
                min_distance_pct=_text(limits.min_distance_pct),
            )
        loss_guard = "not_applicable"
    else:
        threshold = current_price * (Decimal("1") + min_fraction)
        distance_pct = (limit_price - current_price) / current_price * Decimal("100")
        marketable_profit_sell = expanded and limit_price <= threshold
        if not expanded and limit_price < threshold and not cash_funding_active:
            return reject(
                "distance_below_minimum",
                current_price=_text(current_price),
                limit_price=_text(limit_price),
                quantity=_text(quantity),
                threshold=_text(threshold),
                distance_pct=_text(distance_pct),
                min_distance_pct=_text(limits.min_distance_pct),
            )
        # A successful fresh sell preview means the existing avg-cost loss
        # guard ran and passed. We record that provenance instead of
        # reimplementing the guard with a potentially different threshold.
        loss_guard = (
            "cash_funding_exempt"
            if cash_funding_active
            else "parking_sell_exempt"
            if parking_sell
            else "mechanical_loss_cut"
            if mechanical_active
            else "preview_passed"
        )
        if mechanical_active:
            # ROB-1460: the trigger is checked again on the fresh preview. This
            # sell may be marketable, so both caps meter the executable amount,
            # the same rule §156 set for a marketable profit-take. The caps are
            # neither raised nor skipped.
            assert mechanical_binding is not None
            refusal = price_refusal(
                binding=mechanical_binding,
                current_price=current_price,
                limit_price=limit_price,
                average_cost=_decimal(preview.get("avg_buy_price")),
            )
            if refusal is not None:
                return reject("mechanical_loss_cut_refused", mechanical_refusal=refusal)
            notional = max(limit_price, current_price) * quantity
            if notional > per_order_cap:
                return reject(
                    "per_order_cap_exceeded",
                    notional=_text(notional),
                    per_order_cap=_text(per_order_cap),
                )
            daily_after = daily_notional + notional
            if daily_after > limits.daily_cap:
                return reject(
                    "daily_cap_exceeded",
                    daily_notional_after=_text(daily_after),
                    daily_cap=_text(limits.daily_cap),
                )
            profit_details["mechanical_decision_id"] = str(
                mechanical_binding.decision_id
            )
        elif cash_funding_active:
            # §S177: cash-equivalent liquidation funds the already-proved
            # planned buy; it is explicitly not a take-profit classification.
            # A marketable limit sell is allowed, but its executable notional
            # is re-metered against both hard per-order and existing daily caps.
            if limit_price <= current_price:
                cash_funding_details["marketability"] = "cash_funding_marketable"
                notional = max(limit_price, current_price) * quantity
                if notional > per_order_cap:
                    return reject(
                        "per_order_cap_exceeded",
                        notional=_text(notional),
                        per_order_cap=_text(per_order_cap),
                        **parking_details,
                    )
                daily_after = daily_notional + (
                    Decimal("0") if daily_cap_exempt else notional
                )
                if not daily_cap_exempt and daily_after > limits.daily_cap:
                    return reject(
                        "daily_cap_exceeded",
                        daily_notional_after=_text(daily_after),
                        daily_cap=_text(limits.daily_cap),
                    )
        elif parking_sell:
            # This release is for a marketable limit sell only. Keep both ends
            # of the fresh-price band independent of preview and submit.
            if not current_price * Decimal("0.98") <= limit_price <= current_price:
                return reject("parking_sell_price_band_failed")
            parking_details["marketability"] = "parking_sell_marketable"
        elif expanded:
            # ...but the preview guard fails open on unknown cost basis and is
            # bypassable (defensive_trim / loss_cut / mock), so `expanded`
            # proves the profit itself rather than inheriting that verdict.
            verdict = classify_sell_profit(
                limit_price=limit_price,
                quantity=quantity,
                preview=preview,
                limits=limits,
            )
            profit_details = verdict.details
            if verdict.verdict != "take_profit":
                return reject(
                    {
                        "breakeven_band": "breakeven_band",
                        "not_profitable": "expected_pnl_not_positive",
                        "unclassifiable": "sell_classification_unavailable",
                    }[verdict.verdict],
                    **verdict.details,
                )
            loss_guard = "net_profit_proven"
            if marketable_profit_sell:
                # Observable in the durable eligibility projection: this is the
                # sole §156 path on which a fill may precede the veto card.
                profit_details["marketability"] = "marketable_profit_take"
                # A marketable limit sell can execute at the current price, not
                # necessarily its (possibly deeply discounted) limit.  The
                # §106 per-order loss boundary and daily circuit breaker must
                # meter that executable amount.  The preliminary limit-based
                # check above intentionally remains in place for all rungs;
                # this is an additional, stricter check only after the narrow
                # §156 profit-take predicate has proved true.
                notional = max(limit_price, current_price) * quantity
                if notional > per_order_cap:
                    # `per_order_cap` is the effective cap: the ordinary one,
                    # or §163차's raised parking value. The check runs for
                    # parking and non-parking rungs alike -- §163차 changed
                    # this cap's value, it did not remove it.
                    return reject(
                        "per_order_cap_exceeded",
                        notional=_text(notional),
                        per_order_cap=_text(per_order_cap),
                        **parking_details,
                    )
                daily_after = daily_notional + (
                    Decimal("0") if daily_cap_exempt else notional
                )
                if not daily_cap_exempt and daily_after > limits.daily_cap:
                    return reject(
                        "daily_cap_exceeded",
                        daily_notional_after=_text(daily_after),
                        daily_cap=_text(limits.daily_cap),
                    )

    if auto_veto_thesis_summary(group) is None:
        # The post-submit card must name the decision reason.  This sits after
        # every existing safety classifier so missing prose never masks a
        # stronger reason (loss-cut, cap, marketability, tag, or unknown
        # classification), while an otherwise eligible order still cannot
        # reach the broker with an unrenderable veto card.
        return reject("thesis_required_for_veto_card", thesis_present=False)

    return AutoApproveDecision(
        True,
        "eligible",
        {
            **base,
            "current_price": _text(current_price),
            "limit_price": _text(limit_price),
            "distance_pct": _text(distance_pct),
            "min_distance_pct": _text(limits.min_distance_pct),
            "notional": _text(notional),
            "daily_notional_before": _text(daily_notional),
            "daily_notional_after": _text(daily_after),
            "daily_cap_exempt": daily_cap_exempt,
            "per_order_cap": _text(per_order_cap),
            "daily_cap": _text(limits.daily_cap),
            "loss_guard": loss_guard,
            **profit_details,
            **parking_details,
            **cash_funding_details,
        },
    )


def build_auto_approved_message(
    *,
    group: Any,
    rungs: list[Any],
    nonce: str | None,
    policy_version: str,
    display_name: str | None = None,
    binding: DispatchBinding | None,
) -> tuple[str, dict[str, Any]]:
    """Render a compact post-submit summary with a single-use veto button.

    §141차: an auto-approved ``cancel`` gets the same card *without* the veto
    button. A veto cancels the order this proposal just put on the book -- for
    a cancel proposal there is no such order, and the target it retired cannot
    be un-cancelled. Rendering the button anyway would offer an undo that does
    nothing while reporting "🛑 취소됨", which reads as a successful undo. The
    ``replace`` card keeps the button: its replacement rung is live and is
    exactly what a veto is for.
    """
    action = getattr(group, "action", None) or "place"
    vetoable = action != "cancel"
    if vetoable:
        if binding is None or binding.card_kind is not ApprovalCardKind.AUTO_VETO:
            raise ValueError("auto-veto message requires an auto-veto binding")
        if not nonce:
            # A vetoable card without a nonce would render a button no callback
            # can authorize. Fail loudly rather than publish a dead undo.
            raise ValueError("auto-veto card requires a nonce")
    elif binding is not None and binding.card_kind is not ApprovalCardKind.AUTO_VETO:
        raise ValueError("auto-veto message requires an auto-veto binding")
    callback = (
        build_callback_data(
            action="vc",
            proposal_id=group.proposal_id,
            nonce=nonce,
            binding=binding,
        )
        if vetoable
        else None
    )
    header = {
        "cancel": "✅ *자동 취소됨*",
        "replace": "✅ *자동 정정 접수됨*",
    }.get(action, "✅ *자동 접수됨*")
    lines = [
        header,
        f"- 종목: {_format_symbol_label(group.symbol, display_name=display_name)}",
        f"- 방향: `{_escape_inline_code(group.side)}`",
    ]
    target_id = getattr(group, "target_broker_order_id", None)
    if action in ("cancel", "replace") and isinstance(target_id, str) and target_id:
        lines.append(f"- 대상 주문: `{_escape_inline_code(target_id)}`")
    ordered_rungs = sorted(rungs, key=lambda item: item.rung_index)
    quantities = ", ".join(
        f"#{rung.rung_index + 1} {rung.quantity}" for rung in ordered_rungs
    )
    prices = ", ".join(
        f"#{rung.rung_index + 1} {rung.limit_price}" for rung in ordered_rungs
    )
    rationale = auto_veto_thesis_summary(group)
    if rationale is None:
        raise ValueError("auto-veto card requires a non-empty thesis")
    lines.extend(
        [
            f"- 수량: {quantities}",
            f"- 가격: {prices}",
            f"- 핵심 수치: {_build_order_core_metrics(group=group, rungs=ordered_rungs)}",
            f"- 근거: {_escape_markdown(rationale)}",
            f"- 유효기간: {_format_datetime(getattr(group, 'valid_until', None), approximate=False)}",
            f"- `auto:policy@{policy_version}`",
        ]
    )
    detail_url = build_position_detail_url(group.symbol, group.market)
    if detail_url is not None:
        lines.append(f"- /invest 상세: {detail_url}")
    rows: list[list[dict[str, Any]]] = []
    if callback is not None:
        rows.append([{"text": "취소", "callback_data": callback}])
    if detail_url is not None:
        rows.append([{"text": "🔎 /invest 상세", "url": detail_url}])
    return "\n".join(lines), {"inline_keyboard": rows}


__all__ = [
    "AutoApproveDecision",
    "AutoApproveLimits",
    "SellProfitVerdict",
    "auto_veto_thesis_summary",
    "build_auto_approved_message",
    "classify_sell_profit",
    "evaluate_auto_approve_eligibility",
    "find_approval_required_tags",
    "find_approval_required_tag_matches",
    "limits_for_market",
]
