"""Pydantic schema for config/trading_policy.yaml (ROB-646).

The YAML is the single authoritative source of trading judgment thresholds
(seeded verbatim from the ROB-643 playbook policy_keys block). This module
validates its shape; extra="forbid" everywhere so a typo in the operator PR
fails loudly instead of silently dropping a key.
"""

from __future__ import annotations

import math
from datetime import date
from typing import Annotated, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

Lane = Literal["buy", "sell", "discovery"]
Market = Literal["kr", "us", "crypto"]
PostureStateName = Literal[
    "RESTING",
    "CONDITIONAL",
    "ARMED_DEFERRED",
    "DISARMED",
    "EXPIRED_REARMABLE",
]

ThresholdValue = int | float | str | list[int | float] | dict[str, str]
RuleConditionValue = int | float | str | bool | list[int | float | str | bool]
PolicyComparison = Literal["gt", "gte", "lt", "lte", "eq"]
KrBroker = Literal["kis", "toss"]


class OneShareExceptionPolicy(BaseModel):
    """ROB-956 — US shares can't be bought fractionally; if a single share's
    price exceeds a USD notional band's ceiling, allow exactly one share
    instead of blocking the entry outright. absolute_ceiling_usd still hard-
    blocks ultra-high-priced symbols (BRK.A/NVR-class); max_deep_rungs caps
    additional averaging-down exposure on exception entries.

    §664 (2026-09-24) adds the KR mirror: the ceiling is carried in the band's
    own currency, so exactly one of ``absolute_ceiling_usd`` /
    ``absolute_ceiling_krw`` is present and ``PolicyThreshold`` pins it to the
    band's ``unit``."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool
    absolute_ceiling_usd: float | None = None
    absolute_ceiling_krw: float | None = None
    max_deep_rungs: int = Field(ge=1)

    @model_validator(mode="after")
    def _exactly_one_positive_ceiling(self) -> OneShareExceptionPolicy:
        ceilings = [
            value
            for value in (self.absolute_ceiling_usd, self.absolute_ceiling_krw)
            if value is not None
        ]
        if len(ceilings) != 1:
            raise ValueError(
                "one_share_exception requires exactly one of "
                "absolute_ceiling_usd / absolute_ceiling_krw"
            )
        if not math.isfinite(ceilings[0]) or ceilings[0] <= 0:
            raise ValueError("one_share_exception ceiling must be finite and > 0")
        return self

    @property
    def absolute_ceiling_unit(self) -> str:
        return "usd" if self.absolute_ceiling_usd is not None else "krw"

    @property
    def absolute_ceiling(self) -> float:
        ceiling = (
            self.absolute_ceiling_usd
            if self.absolute_ceiling_usd is not None
            else self.absolute_ceiling_krw
        )
        assert ceiling is not None  # guaranteed by the model validator
        return ceiling


class PolicyThreshold(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lanes: list[Lane]
    value: ThresholdValue
    unit: str
    semantics: str
    of: int | None = None
    one_share_exception: OneShareExceptionPolicy | None = None

    @model_validator(mode="after")
    def _one_share_exception_matches_band(self) -> PolicyThreshold:
        exception = self.one_share_exception
        if exception is None:
            return self
        if exception.absolute_ceiling_unit != self.unit:
            raise ValueError(
                f"one_share_exception ceiling unit {exception.absolute_ceiling_unit} "
                f"does not match the band unit {self.unit}"
            )
        if not (
            isinstance(self.value, list)
            and len(self.value) == 2
            and self.value[0] <= self.value[1]
        ):
            raise ValueError("one_share_exception requires a [low, high] band value")
        if exception.absolute_ceiling <= self.value[1]:
            raise ValueError(
                "one_share_exception ceiling must exceed the band upper bound"
            )
        return self


class PolicyDecisionRuleTier(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    conditions: dict[str, RuleConditionValue]
    action: str
    sizing: str


BREAKEVEN_EXTENSION_LADDER_TIER_ID = "breakeven_extension_ladder"
BREAKEVEN_RESERVE_TRIM_TIER_ID = "sell.breakeven_reserve_trim"
NO_RESISTANCE_REFERENCE_EXCLUSION = "no_resistance_reference"
_RESISTANCE_CONDITION_MARKER = "resistance_near_pct"

# §142차 (2026-08-23) — break-even band edge repair, machine-pinned.
#
# Two sell anchors are defined as average_cost × sell.loss_guard_min_multiple
# (1.01). That is EXACTLY the §40차 break-even band edge
# (order_proposals.auto_approve.breakeven_band_pct = 1), and
# ``classify_sell_profit`` compares that band INCLUSIVELY
# (``abs(distance_from_avg) <= band``). Whenever average_cost × 1.01 already
# sits on the market tick grid the ceil snap is a no-op, the rung sits on the
# boundary, and it is classified ``breakeven_band`` instead of ``take_profit``
# -- so the tier's own ``submission_contract`` can never be satisfied.
#
# The repair is local to the two anchors: their EFFECTIVE value is the max of
# the tick-ceiled raw anchor and the first valid tick STRICTLY above the band
# edge. The inclusive comparison in the classifier is deliberately NOT changed
# -- other consumers of that comparison were not audited, and a global
# ``<=`` -> ``<`` edit is out of scope (GPT Pro checkpoint #3, Q4).
BREAKEVEN_BAND_POLICY_KEY = "order_proposals.auto_approve.breakeven_band_pct"
_BAND_CLEARING_OPERAND = (
    "first_valid_tick_strictly_above_average_cost_times_one_plus_breakeven_band"
)
_S142_ANCHOR_REASON = "section_40_breakeven_band_comparison_is_inclusive"
_S142_ANCHOR_VERSION = "2026-08-23.1"


def _validate_band_clearing_anchor(
    conditions: dict[str, RuleConditionValue],
    *,
    tier_id: str,
    prefix: str,
    raw_operand: str,
) -> None:
    """Pin the §142차 effective-anchor contract on one tier.

    Every invariant the operator forbade drifting is asserted, so a later edit
    that silently drops the band-clearing operand, re-points the band key, or
    back-dates the fix fails the build instead of shipping.
    """

    if conditions.get(f"{prefix}_operator") != "max":
        raise ValueError(
            f"{tier_id} requires {prefix}_operator: max -- the repair may only "
            "raise the anchor, never lower it"
        )
    operands = conditions.get(f"{prefix}_operands")
    if operands != [raw_operand, _BAND_CLEARING_OPERAND]:
        raise ValueError(
            f"{tier_id} requires {prefix}_operands "
            f"{[raw_operand, _BAND_CLEARING_OPERAND]}"
        )
    if conditions.get(f"{prefix}_band_policy_key") != BREAKEVEN_BAND_POLICY_KEY:
        raise ValueError(
            f"{tier_id} must derive its band edge from {BREAKEVEN_BAND_POLICY_KEY}, "
            "not a literal"
        )
    if conditions.get(f"{prefix}_reason") != _S142_ANCHOR_REASON:
        raise ValueError(
            f"{tier_id} must record {prefix}_reason: {_S142_ANCHOR_REASON}"
        )
    # The repair buys its way out of the boundary by moving the RUNG, not by
    # loosening the classifier. If a later edit claims the comparison changed,
    # this pin is the thing that has to be deleted first.
    if conditions.get(f"{prefix}_band_comparison_unchanged") is not True:
        raise ValueError(
            f"{tier_id} must declare {prefix}_band_comparison_unchanged: true -- "
            "the §40차 inclusive band comparison is not changed by this repair"
        )
    if conditions.get(f"{prefix}_since_policy_version") != _S142_ANCHOR_VERSION:
        raise ValueError(
            f"{tier_id} must stamp {prefix}_since_policy_version: "
            f"{_S142_ANCHOR_VERSION}"
        )
    if conditions.get(f"{prefix}_retroactive") is not False:
        raise ValueError(
            f"{tier_id} must declare {prefix}_retroactive: false -- placements "
            "made under an earlier policy version are not re-anchored"
        )


# §139차 (2026-08-22) — the two tiers added by §139차 are the first decision
# rules that are not meaningful in every market: the index-ETF admission is a
# KR/US equity-universe rule, and held_majors_support_net is a crypto-only
# LIVE tier. ``markets`` is the structural scope declaration that keeps a
# crypto live tier from being quoted back to a KR or US buy session.
INDEX_ETF_CANDIDATE_TIER_ID = "index_etf_candidate"
HELD_MAJORS_SUPPORT_NET_TIER_ID = "held_majors_support_net"
_NOT_APPLICABLE_GATE = "not_applicable_structurally_absent"
_INDEX_ETF_REQUIRED_EXCLUSIONS = ("leveraged_etf", "inverse_etf")
# §139차 B2 — the per-tier validators below key off the TIER id, so renaming a
# tier silently skips every pin on it. Bind each §139차 rule KEY to the tier id
# it must declare, checked at document level where the key is known.
_S139_REQUIRED_TIER_IDS = {
    "buy.index_etf_candidate": INDEX_ETF_CANDIDATE_TIER_ID,
    "buy.held_majors_support_net": HELD_MAJORS_SUPPORT_NET_TIER_ID,
}
_HELD_MAJORS_REQUIRED_EXCLUSIONS = (
    "new_coin_entry",
    "unheld_symbol",
    "losing_position_averaging_down",
    "market_order",
    "crash_day_new_batch",
)

# §177차 (2026-09-07) — the KR/US mirror of §139차's crypto tier, with the P&L
# sign reversed, plus the loss-cut half of the same three-way classification
# and the advisory dynamic deployment cap. Each of the three is pinned for the
# same reason §139차's tier is: a pre-registration whose scope, size, or
# retirement bar can be edited after the fact is not a pre-registration.
UNDERWATER_SUPPORT_NET_TIER_ID = "underwater_support_net"
LOSS_CUT_CANDIDATE_TIER_ID = "loss_cut_candidate"
DEPLOYMENT_CAP_TIER_ID = "deployment_cap"
_S177_REQUIRED_TIER_IDS = {
    "buy.underwater_support_net": UNDERWATER_SUPPORT_NET_TIER_ID,
    "sell.loss_cut": LOSS_CUT_CANDIDATE_TIER_ID,
    "buy.deployment_cap": DEPLOYMENT_CAP_TIER_ID,
}
_UNDERWATER_REQUIRED_EXCLUSIONS = (
    "new_symbol_entry",
    "profitable_position",
    "thesis_broken",
    "weak_support_only",
    "market_order",
    "gtc_order",
    "crash_day_new_batch",
    "cross_account_average_cost_transfer",
)
_LOSS_CUT_REQUIRED_EXCLUSIONS = (
    "auto_approval",
    "session_initiated_execution",
    "intact_thesis_with_weak_support_only",
    "average_down_eligible_lot",
)
_DEPLOYMENT_CAP_REQUIRED_EXCLUSIONS = (
    "retroactive_violation",
    "proposal_block",
    "forced_unwind",
    "parking_balance_estimation",
)


class PolicyDecisionRule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lanes: list[Lane]
    semantics: str
    tiers: list[PolicyDecisionRuleTier]
    tie_breaks: dict[str, str] = Field(default_factory=dict)
    exclusions: list[str] = Field(default_factory=list)
    # None means "every market", which is what every pre-§139차 rule declares
    # by omission; the field is additive and back-compatible.
    markets: list[Market] | None = None

    @model_validator(mode="after")
    def validate_markets_scope_is_non_empty(self) -> PolicyDecisionRule:
        """An empty ``markets`` list would silently hide the rule everywhere.

        Omitting the key is the sanctioned way to say "all markets"; declaring
        ``markets: []`` is almost certainly a truncation accident, so it fails
        the build instead of quietly disabling a live tier.
        """

        if self.markets is not None and not self.markets:
            raise ValueError(
                "markets must be omitted (all markets) or list at least one market"
            )
        return self

    @model_validator(mode="after")
    def validate_index_etf_candidate_stays_an_equal_candidate(
        self,
    ) -> PolicyDecisionRule:
        """§139차 ③ — the ETF is admitted as a competitor, not as a fallback.

        The retrospective rejected the *allocation* form of this idea ("if N
        rounds produce no candidate, park idle cash in an index ETF") on
        measured grounds: KR 069500 +9.62% vs US VOO -0.51% in the same
        window, i.e. the sign flips by market and picking the market after
        the fact is hindsight. What the operator approved is the narrower
        thing — universe admission on equal terms. Every way the narrow form
        could drift back into the rejected one is asserted here.
        """

        tier = self._tier_by_id(INDEX_ETF_CANDIDATE_TIER_ID)
        if tier is None:
            return self
        conditions = tier.conditions

        # NOT A FALLBACK — none of the three allocation-shaped behaviours may
        # be switched on.
        for key in (
            "slot_reserved_for_etf",
            "promoted_when_candidate_set_empty",
            "idle_cash_allocation_rule",
            "etf_specific_sizing_multiplier",
        ):
            if conditions.get(key) is not False:
                raise ValueError(
                    f"{INDEX_ETF_CANDIDATE_TIER_ID} must declare {key}: false"
                )
        if conditions.get("ranked_against_equities_in_same_pool") is not True:
            raise ValueError(
                f"{INDEX_ETF_CANDIDATE_TIER_ID} must declare "
                "ranked_against_equities_in_same_pool: true"
            )

        # NOT A WAIVER — the gates an ETF *can* satisfy stay on; the ones it
        # structurally cannot are marked not-applicable, never "waived", so no
        # equity can ever inherit the relaxation.
        for key in (
            "rsi_gate_applies",
            "support_strength_gate_applies",
            "support_distance_gate_applies",
        ):
            if conditions.get(key) is not True:
                raise ValueError(f"{INDEX_ETF_CANDIDATE_TIER_ID} must keep {key}: true")
        for key in ("honest_upside_gate", "analyst_gate"):
            if conditions.get(key) != _NOT_APPLICABLE_GATE:
                raise ValueError(
                    f"{INDEX_ETF_CANDIDATE_TIER_ID} must declare {key}: "
                    f"{_NOT_APPLICABLE_GATE}"
                )

        missing = [
            name
            for name in _INDEX_ETF_REQUIRED_EXCLUSIONS
            if name not in self.exclusions
        ]
        if missing:
            raise ValueError(
                f"{INDEX_ETF_CANDIDATE_TIER_ID} must retain exclusions {missing}"
            )
        # Equity-universe rule; crypto has no index ETF to admit.
        if self.markets != ["kr", "us"]:
            raise ValueError(
                f"{INDEX_ETF_CANDIDATE_TIER_ID} is scoped to markets [kr, us]"
            )
        return self

    @model_validator(mode="after")
    def validate_held_majors_support_net_stays_bounded_and_time_boxed(
        self,
    ) -> PolicyDecisionRule:
        """§139차 ⑤ — the only LIVE tier here, so its bounds are machine-pinned.

        This is a pre-registered hypothesis ("상승장이라면 지지선에 매수 걸면
        돈 벌 거잖아") running against measured counter-evidence: ROB-1031's
        60% post-touch breakdown rate with a negative D+20 median, and the
        XRP -8.36% one-hour flush on 2026-08-22. A pre-registration is only
        worth the name if its scope, its size, and its retirement condition
        cannot be edited after the fact, so each is asserted here rather than
        left to prose.
        """

        tier = self._tier_by_id(HELD_MAJORS_SUPPORT_NET_TIER_ID)
        if tier is None:
            return self
        conditions = tier.conditions

        # SCOPE — held, profitable, crypto. The new-coin discovery gate is
        # explicitly untouched, which is only true while this cannot admit an
        # unheld or losing symbol.
        if conditions.get("holding_required") is not True:
            raise ValueError(
                f"{HELD_MAJORS_SUPPORT_NET_TIER_ID} must require holding_required: true"
            )
        if conditions.get("unrealized_pnl_pct_min_exclusive") != 0:
            raise ValueError(
                f"{HELD_MAJORS_SUPPORT_NET_TIER_ID} must require "
                "unrealized_pnl_pct_min_exclusive: 0 (profitable holdings only)"
            )
        if conditions.get("new_coin_discovery_gate_unchanged") is not True:
            raise ValueError(
                f"{HELD_MAJORS_SUPPORT_NET_TIER_ID} must declare "
                "new_coin_discovery_gate_unchanged: true"
            )
        if self.markets != ["crypto"]:
            raise ValueError(
                f"{HELD_MAJORS_SUPPORT_NET_TIER_ID} is scoped to markets [crypto]"
            )

        # ANCHOR — moderate strength is the relaxation the operator approved;
        # the >= 2 independent sources are what pays for it. Neither may drift.
        if conditions.get("support_strength_min") != "moderate":
            raise ValueError(
                f"{HELD_MAJORS_SUPPORT_NET_TIER_ID} anchor strength must be moderate"
            )
        source_min = conditions.get("independent_support_source_count_min")
        if not isinstance(source_min, int) or isinstance(source_min, bool):
            raise ValueError(
                f"{HELD_MAJORS_SUPPORT_NET_TIER_ID} requires a numeric "
                "independent_support_source_count_min"
            )
        if source_min < 2:
            raise ValueError(
                f"{HELD_MAJORS_SUPPORT_NET_TIER_ID} requires at least 2 "
                "independent support sources"
            )
        band = conditions.get("support_distance_from_current_pct_range")
        if (
            not isinstance(band, list)
            or len(band) != 2
            or any(
                not isinstance(edge, int | float) or isinstance(edge, bool)
                for edge in band
            )
        ):
            raise ValueError(
                f"{HELD_MAJORS_SUPPORT_NET_TIER_ID} requires a two-number "
                "support_distance_from_current_pct_range"
            )
        if band != [-12, -3]:
            raise ValueError(
                f"{HELD_MAJORS_SUPPORT_NET_TIER_ID} band must be [-12, -3]"
            )

        # EXECUTION — resting limit only. A market order here would buy the
        # flush instead of resting under it.
        if conditions.get("order_type") != "limit":
            raise ValueError(
                f"{HELD_MAJORS_SUPPORT_NET_TIER_ID} must be order_type: limit"
            )
        if conditions.get("resting_only") is not True:
            raise ValueError(
                f"{HELD_MAJORS_SUPPORT_NET_TIER_ID} must be resting_only: true"
            )
        if conditions.get("per_order_cap_raised") is not False:
            raise ValueError(
                f"{HELD_MAJORS_SUPPORT_NET_TIER_ID} must declare "
                "per_order_cap_raised: false — it rides the existing cap"
            )

        # SIZE — per-coin and tier caps, and the per-(coin, level) once rule.
        per_coin = conditions.get("max_notional_krw_per_coin")
        per_tier = conditions.get("max_notional_krw_per_tier")
        if per_coin != 300000:
            raise ValueError(
                f"{HELD_MAJORS_SUPPORT_NET_TIER_ID} per-coin cap must be 300000 KRW"
            )
        if per_tier != 900000:
            raise ValueError(
                f"{HELD_MAJORS_SUPPORT_NET_TIER_ID} tier cap must be 900000 KRW"
            )
        if (
            conditions.get(
                "max_placements_per_coin_per_support_level_per_policy_version"
            )
            != 1
        ):
            raise ValueError(
                f"{HELD_MAJORS_SUPPORT_NET_TIER_ID} allows one placement per "
                "coin per support level per policy version"
            )

        # SCORING — a pre-registration with no scoring obligation is just an
        # authorization, and the retirement bar must predate the batches.
        if conditions.get("forecast_save_required") is not True:
            raise ValueError(
                f"{HELD_MAJORS_SUPPORT_NET_TIER_ID} must require forecast_save"
            )
        review_date = conditions.get("review_date")
        if not isinstance(review_date, str):
            raise ValueError(
                f"{HELD_MAJORS_SUPPORT_NET_TIER_ID} requires a review_date"
            )
        date.fromisoformat(review_date)
        if conditions.get("retire_unless_filled_cohort_d20_median_pct_min") != 0:
            raise ValueError(
                f"{HELD_MAJORS_SUPPORT_NET_TIER_ID} retirement bar requires a "
                "filled-cohort D+20 median floor of 0"
            )
        if (
            conditions.get(
                "retire_unless_filled_cohort_d20_lower_quartile_pct_min_exclusive"
            )
            != -8
        ):
            raise ValueError(
                f"{HELD_MAJORS_SUPPORT_NET_TIER_ID} retirement bar requires a "
                "filled-cohort D+20 lower-quartile floor of -8"
            )

        # ENFORCEMENT SURFACE (B1) — the tier is advisory like every other
        # tier here. Saying so is the honest description, so it is pinned:
        # a later edit claiming this tier is code-enforced, or claiming a
        # machine "major" allowlist exists, fails the build instead of
        # shipping a promise the repo cannot keep.
        if conditions.get("enforcement_surface") != "advisory_session_contract":
            raise ValueError(
                f"{HELD_MAJORS_SUPPORT_NET_TIER_ID} must declare "
                "enforcement_surface: advisory_session_contract"
            )
        if (
            conditions.get("code_enforced_boundary")
            != "crypto_per_order_auto_approve_cap_then_card"
        ):
            raise ValueError(
                f"{HELD_MAJORS_SUPPORT_NET_TIER_ID} must name the only "
                "code-enforced boundary: crypto_per_order_auto_approve_cap_then_card"
            )
        if (
            conditions.get("major_classification")
            != "session_judgment_no_machine_allowlist"
        ):
            raise ValueError(
                f"{HELD_MAJORS_SUPPORT_NET_TIER_ID} must declare "
                "major_classification: session_judgment_no_machine_allowlist — "
                "the tier carries no coin allowlist or classifier"
            )

        # CRASH REGIME — explicitly NOT the preplanned ladder's "keep".
        if conditions.get("crash_day_new_batch_suspended") is not True:
            raise ValueError(
                f"{HELD_MAJORS_SUPPORT_NET_TIER_ID} must suspend new batches on "
                "a crash day"
            )
        drawdown = conditions.get("crypto_crash_24h_drawdown_pct_max")
        if not isinstance(drawdown, int | float) or isinstance(drawdown, bool):
            raise ValueError(
                f"{HELD_MAJORS_SUPPORT_NET_TIER_ID} requires a numeric "
                "crypto_crash_24h_drawdown_pct_max"
            )
        # Pinned, not bounded: a MORE negative threshold is the loosening that
        # matters (it keeps batching through a deeper crash), and a less
        # negative one silently redefines "crash" for this tier only. §139차
        # fixed the number at -10%, so drift in either direction fails.
        if drawdown != -10:
            raise ValueError(
                f"{HELD_MAJORS_SUPPORT_NET_TIER_ID} crash suspension triggers at a "
                "-10% 24h drawdown"
            )

        missing = [
            name
            for name in _HELD_MAJORS_REQUIRED_EXCLUSIONS
            if name not in self.exclusions
        ]
        if missing:
            raise ValueError(
                f"{HELD_MAJORS_SUPPORT_NET_TIER_ID} must retain exclusions {missing}"
            )
        return self

    @model_validator(mode="after")
    def validate_underwater_support_net_stays_bounded_and_time_boxed(
        self,
    ) -> PolicyDecisionRule:
        """§177차 — the losing-lot mirror of §139차, pinned the same way.

        This tier authorises averaging DOWN, which is the direction that turns
        a bad thesis into a bigger one: every clause that keeps it narrow is
        asserted here rather than left to prose, so a later edit that admits a
        profitable lot, drops the loss floor, widens the support band, removes
        the 50% size cap, or lets the rung rest overnight fails the build.
        """

        tier = self._tier_by_id(UNDERWATER_SUPPORT_NET_TIER_ID)
        if tier is None:
            return self
        conditions = tier.conditions

        # SCOPE — held, LOSING, per account lot, KR/US equities.
        if conditions.get("holding_required") is not True:
            raise ValueError(
                f"{UNDERWATER_SUPPORT_NET_TIER_ID} must require holding_required: true"
            )
        if conditions.get("account_lot_scoped") is not True:
            raise ValueError(
                f"{UNDERWATER_SUPPORT_NET_TIER_ID} must declare "
                "account_lot_scoped: true — average cost is per account, so an "
                "add at another broker does not lower this lot's average"
            )
        # The sign is the whole difference from §139차. -8 is INCLUSIVE, which
        # is what the §0 classification formula ("손실 <= -8%") says; the key
        # name carries the comparison so the two cannot drift apart.
        if conditions.get("unrealized_pnl_pct_max_inclusive") != -8:
            raise ValueError(
                f"{UNDERWATER_SUPPORT_NET_TIER_ID} must require "
                "unrealized_pnl_pct_max_inclusive: -8 (losing lots only)"
            )
        if "unrealized_pnl_pct_min_exclusive" in conditions:
            raise ValueError(
                f"{UNDERWATER_SUPPORT_NET_TIER_ID} must not carry the §139차 "
                "profitable-lot floor — this tier is the losing-lot mirror"
            )
        if conditions.get("thesis_alive_evidence_required") is not True:
            raise ValueError(
                f"{UNDERWATER_SUPPORT_NET_TIER_ID} must require "
                "thesis_alive_evidence_required: true — averaging into a dead "
                "thesis is the sell.loss_cut branch, not this one"
            )
        if conditions.get("new_symbol_discovery_gate_unchanged") is not True:
            raise ValueError(
                f"{UNDERWATER_SUPPORT_NET_TIER_ID} must declare "
                "new_symbol_discovery_gate_unchanged: true"
            )
        # ROB-1301/ROB-1351 measure a NEW-ENTRY discovery population. This tier
        # is held-lot only, so it must say so in a way an edit cannot silently
        # drop while widening the tier into discovery.
        if conditions.get("buy_gate_ab_shadow_population_unchanged") is not True:
            raise ValueError(
                f"{UNDERWATER_SUPPORT_NET_TIER_ID} must declare "
                "buy_gate_ab_shadow_population_unchanged: true"
            )
        if self.markets != ["kr", "us"]:
            raise ValueError(
                f"{UNDERWATER_SUPPORT_NET_TIER_ID} is scoped to markets [kr, us]"
            )

        # ANCHOR — identical to §139차: moderate strength bought with >= 2
        # independent families, inside the same [-12, -3] band. The -3 edge is
        # also what keeps the rung on the existing auto-approve distance lane.
        if conditions.get("support_strength_min") != "moderate":
            raise ValueError(
                f"{UNDERWATER_SUPPORT_NET_TIER_ID} anchor strength must be moderate"
            )
        source_min = conditions.get("independent_support_source_count_min")
        if not isinstance(source_min, int) or isinstance(source_min, bool):
            raise ValueError(
                f"{UNDERWATER_SUPPORT_NET_TIER_ID} requires a numeric "
                "independent_support_source_count_min"
            )
        if source_min < 2:
            raise ValueError(
                f"{UNDERWATER_SUPPORT_NET_TIER_ID} requires at least 2 "
                "independent support sources"
            )
        if conditions.get("support_distance_from_current_pct_range") != [-12, -3]:
            raise ValueError(f"{UNDERWATER_SUPPORT_NET_TIER_ID} band must be [-12, -3]")
        # The improvement floor is what stops a token add that consumes cash
        # and moves the escape price by nothing.
        if conditions.get("required_rebound_improvement_pct_min") != 3:
            raise ValueError(
                f"{UNDERWATER_SUPPORT_NET_TIER_ID} requires a >= 3 percentage "
                "point required-rebound improvement after the cap is applied"
            )
        if conditions.get("required_rebound_guard_policy_key") != (
            "sell.loss_guard_min_multiple"
        ):
            raise ValueError(
                f"{UNDERWATER_SUPPORT_NET_TIER_ID} must derive its escape price "
                "from sell.loss_guard_min_multiple, not a literal"
            )

        # EXECUTION — resting DAY limit, regenerated daily. KR/US have no GTC,
        # so "leave it and wait" is structurally unavailable here (§139차's
        # crypto twin rests GTC; that difference must not be copied over).
        if conditions.get("order_type") != "limit":
            raise ValueError(
                f"{UNDERWATER_SUPPORT_NET_TIER_ID} must be order_type: limit"
            )
        if conditions.get("resting_only") is not True:
            raise ValueError(
                f"{UNDERWATER_SUPPORT_NET_TIER_ID} must be resting_only: true"
            )
        if conditions.get("tif") != "DAY":
            raise ValueError(f"{UNDERWATER_SUPPORT_NET_TIER_ID} must be tif: DAY")
        if conditions.get("gtc") != "FORBIDDEN":
            raise ValueError(
                f"{UNDERWATER_SUPPORT_NET_TIER_ID} must declare gtc: FORBIDDEN"
            )
        if conditions.get("daily_regeneration") != "REQUIRED":
            raise ValueError(
                f"{UNDERWATER_SUPPORT_NET_TIER_ID} must declare "
                "daily_regeneration: REQUIRED — a DAY order dies at the close"
            )
        if conditions.get("per_order_cap_raised") is not False:
            raise ValueError(
                f"{UNDERWATER_SUPPORT_NET_TIER_ID} must declare "
                "per_order_cap_raised: false — it rides the existing cap"
            )

        # SIZE — 50% of the existing position, the §127차 cap adopted
        # unchanged, and one placement per symbol per day.
        if conditions.get("max_add_notional_pct_of_position") != 50:
            raise ValueError(
                f"{UNDERWATER_SUPPORT_NET_TIER_ID} size cap must be 50% of the "
                "existing position notional"
            )
        # #877 — the approved one-share exception is a declared, bounded
        # sizing rule, not an omission: removing it or claiming a different
        # rounding must fail the build rather than silently revert behaviour.
        if conditions.get("one_share_exception_for_adds") is not True:
            raise ValueError(
                f"{UNDERWATER_SUPPORT_NET_TIER_ID} must declare "
                "one_share_exception_for_adds: true — a below-one-share 50% "
                "computation rounds to exactly one share, bounded by the "
                "existing caps and orderable cash"
            )
        if conditions.get("max_placements_per_symbol_per_day") != 1:
            raise ValueError(
                f"{UNDERWATER_SUPPORT_NET_TIER_ID} allows one placement per "
                "symbol per day"
            )
        # An add is partially fillable without harm (unlike the reserve-net
        # A_limit rung, whose whole size is the averaging target).
        if conditions.get("partial_fill") != "allowed":
            raise ValueError(
                f"{UNDERWATER_SUPPORT_NET_TIER_ID} must declare partial_fill: allowed"
            )
        # Recording that the new-entry bands do not reach a held-lot add is a
        # scope statement. Pinning the reason keeps it from being read later as
        # a waiver that a new entry could inherit.
        if conditions.get("per_symbol_notional_band_applies") is not False:
            raise ValueError(
                f"{UNDERWATER_SUPPORT_NET_TIER_ID} must declare "
                "per_symbol_notional_band_applies: false"
            )
        if conditions.get("per_symbol_notional_band_scope_reason") != (
            "bands_are_scoped_to_new_entries"
        ):
            raise ValueError(
                f"{UNDERWATER_SUPPORT_NET_TIER_ID} must record "
                "per_symbol_notional_band_scope_reason: "
                "bands_are_scoped_to_new_entries — this is the bands' own scope, "
                "not a waiver"
            )

        # REVIEW — the KR add lane already carries an R-931 review; §139차's
        # crypto tier does not, and that difference must not be lost.
        if conditions.get("r931_review_required") != "PASS":
            raise ValueError(
                f"{UNDERWATER_SUPPORT_NET_TIER_ID} must inherit "
                "r931_review_required: PASS from the KR add lane"
            )
        if conditions.get("r931_review_max_age_days") != 7:
            raise ValueError(
                f"{UNDERWATER_SUPPORT_NET_TIER_ID} must inherit "
                "r931_review_max_age_days: 7"
            )

        # SCORING — same shape as §139차: a fixed review date and a retirement
        # bar that predates the batches.
        if conditions.get("forecast_save_required") is not True:
            raise ValueError(
                f"{UNDERWATER_SUPPORT_NET_TIER_ID} must require forecast_save"
            )
        # D20 (task161) — measurement declaration only. The schema pins the
        # contract so a later policy edit cannot turn a market-calendar
        # measurement into calendar-day counting, an average-price outcome, or
        # an unconditional retirement rule. It does not implement scoring.
        d20_contract = {
            "outcome_rule_version": "underwater-d20-v1",
            "d20_market_scope": ["kr", "us"],
            "d20_measurement_unit": "market_calendar_trading_days",
            "d20_horizon_trading_days": 20,
            "d20_calendar_rule": (
                "applicable_market_calendar_not_calendar_days_or_weekends_only"
            ),
            "d20_anchor_rule": "actual_fill_date_is_d0",
            "d20_partial_or_multiple_fill_anchor": "last_actual_fill_date",
            "d20_unfilled_order_cohort_status": "excluded_not_filled",
            "d20_price_basis": (
                "close_vs_order_actual_execution_price_not_position_average_cost"
            ),
            "d20_execution_price_is_not_position_average_cost": True,
            "d20_maturity_rule": "censor_unmatured_observations",
            "d20_mature_sample_count_field": "n",
            "d20_insufficient_sample_rule": "n_lt_5",
            "d20_insufficient_sample_status": "INSUFFICIENT_SAMPLE",
            "d20_insufficient_sample_disposition": "defer_review",
            "d20_retirement_rule": (
                "retired_unless_mature_median_gte_0_and_lower_quartile_gt_minus_8"
            ),
            "d20_effective_fill_date": "2026-09-08",
            "d20_prior_forecasts": "unchanged",
            "d20_scorer_implemented": False,
            "d20_automation": "measurement_only_no_schedule_batch_stop_or_cancel",
            # #877 — the cohort tag a one-share-rounded add carries into the
            # underwater-d20-v1 record. Declaring the field name is the whole
            # contract; the window and thresholds above are unchanged.
            "d20_sizing_flag_field": "rounded_up_to_one_share",
        }
        for key, expected in d20_contract.items():
            actual = conditions.get(key)
            if type(actual) is not type(expected) or actual != expected:
                raise ValueError(
                    f"{UNDERWATER_SUPPORT_NET_TIER_ID} D20 contract requires "
                    f"{key}: {expected!r}"
                )
        review_date = conditions.get("review_date")
        if not isinstance(review_date, str):
            raise ValueError(f"{UNDERWATER_SUPPORT_NET_TIER_ID} requires a review_date")
        date.fromisoformat(review_date)
        if conditions.get("retire_unless_filled_cohort_d20_median_pct_min") != 0:
            raise ValueError(
                f"{UNDERWATER_SUPPORT_NET_TIER_ID} retirement bar requires a "
                "filled-cohort D+20 median floor of 0"
            )
        if (
            conditions.get(
                "retire_unless_filled_cohort_d20_lower_quartile_pct_min_exclusive"
            )
            != -8
        ):
            raise ValueError(
                f"{UNDERWATER_SUPPORT_NET_TIER_ID} retirement bar requires a "
                "filled-cohort D+20 lower-quartile floor of -8"
            )

        # ENFORCEMENT SURFACE — the honest description, pinned so a later edit
        # cannot claim a machine guard this repo does not have.
        if conditions.get("enforcement_surface") != "advisory_session_contract":
            raise ValueError(
                f"{UNDERWATER_SUPPORT_NET_TIER_ID} must declare "
                "enforcement_surface: advisory_session_contract"
            )
        if (
            conditions.get("code_enforced_boundary")
            != "per_order_auto_approve_cap_then_card"
        ):
            raise ValueError(
                f"{UNDERWATER_SUPPORT_NET_TIER_ID} must name the only "
                "code-enforced boundary: per_order_auto_approve_cap_then_card"
            )
        if conditions.get("crash_day_new_batch_suspended") is not True:
            raise ValueError(
                f"{UNDERWATER_SUPPORT_NET_TIER_ID} must suspend new batches on "
                "a crash day"
            )

        missing = [
            name
            for name in _UNDERWATER_REQUIRED_EXCLUSIONS
            if name not in self.exclusions
        ]
        if missing:
            raise ValueError(
                f"{UNDERWATER_SUPPORT_NET_TIER_ID} must retain exclusions {missing}"
            )
        return self

    @model_validator(mode="after")
    def validate_loss_cut_classification_stays_advisory(
        self,
    ) -> PolicyDecisionRule:
        """§177차 — the loss-cut half of the three-way underwater verdict.

        This rule classifies; it must never acquire an execution surface. The
        two branches are alternatives (a broken thesis is sufficient at any
        depth, depth alone never is), and the -40% branch is gated on
        weak-only support precisely so that it cannot overlap the
        averaging-down tier.
        """

        tier = self._tier_by_id(LOSS_CUT_CANDIDATE_TIER_ID)
        if tier is None:
            return self
        conditions = tier.conditions

        if conditions.get("holding_required") is not True:
            raise ValueError(
                f"{LOSS_CUT_CANDIDATE_TIER_ID} must require holding_required: true"
            )
        if conditions.get("account_lot_scoped") is not True:
            raise ValueError(
                f"{LOSS_CUT_CANDIDATE_TIER_ID} must declare account_lot_scoped: true"
            )
        if conditions.get("thesis_broken_is_sufficient") is not True:
            raise ValueError(
                f"{LOSS_CUT_CANDIDATE_TIER_ID} must declare "
                "thesis_broken_is_sufficient: true"
            )
        if conditions.get("deep_loss_unrealized_pnl_pct_max_inclusive") != -40:
            raise ValueError(
                f"{LOSS_CUT_CANDIDATE_TIER_ID} deep-loss branch triggers at -40% "
                "inclusive"
            )
        # Without this the -40% branch would swallow lots that the
        # averaging-down tier admits, and the classification would stop being
        # mutually exclusive.
        if conditions.get("deep_loss_requires_weak_support_only") is not True:
            raise ValueError(
                f"{LOSS_CUT_CANDIDATE_TIER_ID} deep-loss branch requires "
                "weak-only support so it cannot overlap "
                f"{UNDERWATER_SUPPORT_NET_TIER_ID}"
            )
        if conditions.get("branches_are_alternatives_not_cumulative") is not True:
            raise ValueError(
                f"{LOSS_CUT_CANDIDATE_TIER_ID} must declare "
                "branches_are_alternatives_not_cumulative: true"
            )
        if conditions.get("mutually_exclusive_with") != "buy.underwater_support_net":
            raise ValueError(
                f"{LOSS_CUT_CANDIDATE_TIER_ID} must name "
                "mutually_exclusive_with: buy.underwater_support_net"
            )
        if conditions.get("residual_class") != "hold":
            raise ValueError(
                f"{LOSS_CUT_CANDIDATE_TIER_ID} must declare residual_class: hold — "
                "hold is a verdict, not a missing judgement"
            )

        # NO EXECUTION SURFACE.
        if conditions.get("approval_required") is not True:
            raise ValueError(
                f"{LOSS_CUT_CANDIDATE_TIER_ID} must require operator approval"
            )
        if conditions.get("auto_approve") is not False:
            raise ValueError(
                f"{LOSS_CUT_CANDIDATE_TIER_ID} must declare auto_approve: false"
            )
        if conditions.get("retrospective_required") is not True:
            raise ValueError(
                f"{LOSS_CUT_CANDIDATE_TIER_ID} must require a retrospective"
            )
        if conditions.get("exit_intent") != "loss_cut":
            raise ValueError(
                f"{LOSS_CUT_CANDIDATE_TIER_ID} must route through exit_intent: loss_cut"
            )
        if conditions.get("max_slip_policy_key") != "sell.loss_cut_max_slip":
            raise ValueError(
                f"{LOSS_CUT_CANDIDATE_TIER_ID} must reference the existing "
                "sell.loss_cut_max_slip guard rather than restate a number"
            )
        if conditions.get("loss_guard_policy_key") != "sell.loss_guard_min_multiple":
            raise ValueError(
                f"{LOSS_CUT_CANDIDATE_TIER_ID} must reference the existing "
                "sell.loss_guard_min_multiple guard"
            )
        if self.markets != ["kr", "us"]:
            raise ValueError(
                f"{LOSS_CUT_CANDIDATE_TIER_ID} is scoped to markets [kr, us]"
            )

        missing = [
            name
            for name in _LOSS_CUT_REQUIRED_EXCLUSIONS
            if name not in self.exclusions
        ]
        if missing:
            raise ValueError(
                f"{LOSS_CUT_CANDIDATE_TIER_ID} must retain exclusions {missing}"
            )
        return self

    @model_validator(mode="after")
    def validate_deployment_cap_stays_advisory_and_forward_only(
        self,
    ) -> PolicyDecisionRule:
        """§177차 — the dynamic cap, pinned against the two ways it goes wrong.

        (1) A ratio whose denominator is orderable cash SHRINKS as orders
        fill, so an already-placed deployment can breach a later cap without
        any new decision. The forward-only clause is the whole reason the cap
        is safe to state, so it is machine-pinned.
        (2) The parking term has no repository balance source (``cash_yields``
        is a rate table). Estimating it would inflate the cap silently, so
        "missing or unreadable means zero" is pinned; a stale stored value
        stays at face value with a warning label instead (hk 6017).
        """

        tier = self._tier_by_id(DEPLOYMENT_CAP_TIER_ID)
        if tier is None:
            return self
        conditions = tier.conditions

        coefficient = conditions.get("coefficient_pct")
        if coefficient != 45:
            raise ValueError(
                f"{DEPLOYMENT_CAP_TIER_ID} coefficient is 45 percent "
                "(operator decision 2026-09-07)"
            )
        if conditions.get("denominator_terms") != [
            "broker_orderable_total_krw",
            "parking_balance_krw",
        ]:
            raise ValueError(
                f"{DEPLOYMENT_CAP_TIER_ID} denominator is broker orderable cash "
                "plus parking cash, in that order"
            )
        if conditions.get("denominator_currency") != "KRW":
            raise ValueError(f"{DEPLOYMENT_CAP_TIER_ID} denominator is KRW")
        if conditions.get("parking_balance_source") != "user_settings.manual_cash":
            raise ValueError(
                f"{DEPLOYMENT_CAP_TIER_ID} must name its parking balance source"
            )
        if conditions.get("parking_balance_missing_or_unreadable_value") != 0:
            raise ValueError(
                f"{DEPLOYMENT_CAP_TIER_ID} must read a missing or unreadable "
                "parking balance as 0"
            )
        if conditions.get("parking_balance_stale_value") != "stored_face_value":
            raise ValueError(
                f"{DEPLOYMENT_CAP_TIER_ID} must read a stale parking balance "
                "at its stored face value (hk 6017, operator 2026-11-21)"
            )
        if "parking_balance_missing_or_stale_value" in conditions:
            raise ValueError(
                f"{DEPLOYMENT_CAP_TIER_ID} retired "
                "parking_balance_missing_or_stale_value — a stale parking "
                "balance is no longer zeroed (hk 6017)"
            )
        if conditions.get("parking_balance_estimation") != "FORBIDDEN":
            raise ValueError(
                f"{DEPLOYMENT_CAP_TIER_ID} must declare "
                "parking_balance_estimation: FORBIDDEN"
            )
        if conditions.get("cash_yields_is_rate_table_not_balance_source") is not True:
            raise ValueError(
                f"{DEPLOYMENT_CAP_TIER_ID} must record that cash_yields carries "
                "rates, not balances"
            )
        if conditions.get("evaluated_at") != "new_deployment_only":
            raise ValueError(
                f"{DEPLOYMENT_CAP_TIER_ID} is evaluated at new-deployment time only"
            )
        if conditions.get("retroactive_violation") is not False:
            raise ValueError(
                f"{DEPLOYMENT_CAP_TIER_ID} must declare retroactive_violation: "
                "false — a filling order shrinks the denominator and would "
                "otherwise put existing deployments in breach"
            )
        if conditions.get("unwind_existing_deployment") != "FORBIDDEN":
            raise ValueError(
                f"{DEPLOYMENT_CAP_TIER_ID} must declare "
                "unwind_existing_deployment: FORBIDDEN"
            )
        if conditions.get("recalculation_cadence") != "weekly":
            raise ValueError(f"{DEPLOYMENT_CAP_TIER_ID} recalculates weekly")
        if conditions.get("blocks_proposal") is not False:
            raise ValueError(
                f"{DEPLOYMENT_CAP_TIER_ID} must declare blocks_proposal: false"
            )
        if conditions.get("enforcement_surface") != "advisory_session_contract":
            raise ValueError(
                f"{DEPLOYMENT_CAP_TIER_ID} must declare "
                "enforcement_surface: advisory_session_contract"
            )

        missing = [
            name
            for name in _DEPLOYMENT_CAP_REQUIRED_EXCLUSIONS
            if name not in self.exclusions
        ]
        if missing:
            raise ValueError(
                f"{DEPLOYMENT_CAP_TIER_ID} must retain exclusions {missing}"
            )
        return self

    def _tier_by_id(self, tier_id: str) -> PolicyDecisionRuleTier | None:
        matches = [tier for tier in self.tiers if tier.id == tier_id]
        if not matches:
            return None
        if len(matches) > 1:
            raise ValueError(f"{tier_id} must be declared exactly once")
        return matches[0]

    @model_validator(mode="after")
    def validate_breakeven_extension_ladder_stays_a_fallback(
        self,
    ) -> PolicyDecisionRule:
        """ROB-1298 §115차 — machine-enforce the fallback contract.

        The §115차 tier closes the zero-fresh-named-resistance profit-take gap.
        It must stay a *fallback* for that excluded case, never a replacement
        for the named-resistance tiers and never a route that reopens them by
        deleting the ``no_resistance_reference`` exclusion. Every invariant the
        operator forbade drifting is asserted here so the drift fails the build
        instead of silently shipping.
        """

        tier_ids = [tier.id for tier in self.tiers]
        if BREAKEVEN_EXTENSION_LADDER_TIER_ID not in tier_ids:
            return self

        # NO_EXCLUSION_REMOVAL — the dedicated tier is the only sanctioned fix;
        # dropping the exclusion is explicitly not.
        if NO_RESISTANCE_REFERENCE_EXCLUSION not in self.exclusions:
            raise ValueError(
                f"{BREAKEVEN_EXTENSION_LADDER_TIER_ID} requires the "
                f"{NO_RESISTANCE_REFERENCE_EXCLUSION!r} exclusion to be retained"
            )

        # FALLBACK_ORDER — declared last, so first-match-wins can only reach it
        # after every named-resistance tier has failed.
        if tier_ids[-1] != BREAKEVEN_EXTENSION_LADDER_TIER_ID:
            raise ValueError(
                f"{BREAKEVEN_EXTENSION_LADDER_TIER_ID} must be the last declared "
                "tier so named-resistance tiers keep priority"
            )
        if tier_ids.count(BREAKEVEN_EXTENSION_LADDER_TIER_ID) != 1:
            raise ValueError(
                f"{BREAKEVEN_EXTENSION_LADDER_TIER_ID} must be declared exactly once"
            )

        priority = self.tie_breaks.get("tier_priority")
        if priority is None:
            raise ValueError(
                f"{BREAKEVEN_EXTENSION_LADDER_TIER_ID} requires tie_breaks."
                "tier_priority to state the fallback order"
            )
        if [part.strip() for part in priority.split(">")] != tier_ids:
            raise ValueError(
                "tie_breaks.tier_priority must match the declared tier order "
                f"{tier_ids}"
            )

        tier = self.tiers[-1]
        conditions = tier.conditions

        # Eligibility — reachable only when the holding has zero fresh named
        # resistance, i.e. exactly the excluded case.
        if conditions.get("fresh_named_resistance_count_eq") != 0:
            raise ValueError(
                f"{BREAKEVEN_EXTENSION_LADDER_TIER_ID} must require "
                "fresh_named_resistance_count_eq: 0"
            )
        if (
            conditions.get("matched_exclusion_case")
            != NO_RESISTANCE_REFERENCE_EXCLUSION
        ):
            raise ValueError(
                f"{BREAKEVEN_EXTENSION_LADDER_TIER_ID} must declare "
                f"matched_exclusion_case: {NO_RESISTANCE_REFERENCE_EXCLUSION}"
            )
        if conditions.get("resistance_tier_fallback_only") is not True:
            raise ValueError(
                f"{BREAKEVEN_EXTENSION_LADDER_TIER_ID} must declare "
                "resistance_tier_fallback_only: true"
            )
        # A resistance-proximity condition here would let the fallback tier
        # speak about holdings that still have a resistance frame.
        resistance_keys = [
            key for key in conditions if _RESISTANCE_CONDITION_MARKER in key
        ]
        if resistance_keys:
            raise ValueError(
                f"{BREAKEVEN_EXTENSION_LADDER_TIER_ID} must not carry "
                f"resistance-proximity conditions: {resistance_keys}"
            )

        # SIZING_REUSE — no new quantity rule is invented by this tier.
        if tier.sizing != "existing_trim_rule":
            raise ValueError(
                f"{BREAKEVEN_EXTENSION_LADDER_TIER_ID} must reuse the existing "
                "trim sizing rule (sizing: existing_trim_rule)"
            )

        # Anchors — 3 strictly ascending profit-side multiples of average cost,
        # the lowest of which quotes the existing loss-guard multiple key.
        if (
            conditions.get("anchor_lowest_rung_policy_key")
            != "sell.loss_guard_min_multiple"
        ):
            raise ValueError(
                f"{BREAKEVEN_EXTENSION_LADDER_TIER_ID} lowest rung must quote "
                "sell.loss_guard_min_multiple"
            )
        multiples = conditions.get("anchor_average_cost_multiples")
        if not isinstance(multiples, list) or not multiples:
            raise ValueError(
                f"{BREAKEVEN_EXTENSION_LADDER_TIER_ID} requires a non-empty "
                "anchor_average_cost_multiples list"
            )
        if any(
            not isinstance(value, int | float) or isinstance(value, bool)
            for value in multiples
        ):
            raise ValueError(
                f"{BREAKEVEN_EXTENSION_LADDER_TIER_ID} anchor multiples must be numeric"
            )
        if conditions.get("rungs_max") != len(multiples):
            raise ValueError(
                f"{BREAKEVEN_EXTENSION_LADDER_TIER_ID} rungs_max must equal the "
                "number of declared anchor multiples"
            )
        if any(value <= 1 for value in multiples):
            raise ValueError(
                f"{BREAKEVEN_EXTENSION_LADDER_TIER_ID} anchor multiples must all "
                "sit above average cost"
            )
        if any(a >= b for a, b in zip(multiples, multiples[1:], strict=False)):
            raise ValueError(
                f"{BREAKEVEN_EXTENSION_LADDER_TIER_ID} anchor multiples must be "
                "strictly ascending"
            )

        # A sell-side rung rounds up onto the tick grid; rounding down could
        # place a rung below the loss-guard anchor it quotes.
        if conditions.get("tick_snap_direction") != "ceil":
            raise ValueError(
                f"{BREAKEVEN_EXTENSION_LADDER_TIER_ID} must snap rungs up "
                "(tick_snap_direction: ceil)"
            )

        # §142차 — rung 1 sits exactly on the §40차 break-even band edge, which
        # is compared inclusively; clear it by one tick and no more.
        _validate_band_clearing_anchor(
            conditions,
            tier_id=BREAKEVEN_EXTENSION_LADDER_TIER_ID,
            prefix="tier1_effective_anchor",
            raw_operand="tick_ceil_average_cost_times_lowest_multiple",
        )
        # Scope pin: rungs 2 and 3 are far outside the band and must not be
        # dragged into this repair.
        if conditions.get("tier1_effective_anchor_scope") != "lowest_rung_only":
            raise ValueError(
                f"{BREAKEVEN_EXTENSION_LADDER_TIER_ID} must declare "
                "tier1_effective_anchor_scope: lowest_rung_only"
            )

        return self

    @model_validator(mode="after")
    def validate_breakeven_reserve_trim_clears_the_band_edge(
        self,
    ) -> PolicyDecisionRule:
        """§142차 — the reserve-trim post-max anchor has the same conflict.

        Its anchor is ``max(average_cost × loss_guard, d7_compliant_lowest_price)``
        snapped up onto the tick grid. When the guard operand wins the max the
        result is the break-even band edge itself, so the identical repair
        applies. When the D7 operand wins, the band-clearing operand is inert.
        """

        tier = self._tier_by_id(BREAKEVEN_RESERVE_TRIM_TIER_ID)
        if tier is None:
            return self
        _validate_band_clearing_anchor(
            tier.conditions,
            tier_id=BREAKEVEN_RESERVE_TRIM_TIER_ID,
            prefix="post_max_effective_anchor",
            raw_operand="tick_ceil_post_max_anchor",
        )
        return self


class SupportReserveNetAutoSubmitNotional(BaseModel):
    """The existing, unchanged auto-submit ceiling by settlement currency."""

    model_config = ConfigDict(extra="forbid")

    krw: Literal[200000]
    usd: Literal[150]


class SupportReserveNetCashReservation(BaseModel):
    """Reserve-net cash accounting contract; advisory until a future consumer.

    This schema deliberately describes the fail-closed accounting boundary but
    does not implement it in an order-proposal or broker service.
    """

    model_config = ConfigDict(extra="forbid")

    net_orderable: Literal[
        "fresh_broker_orderable_cash_minus_same_account_currency_pending_required_cash"
    ]
    pending_required_cash_scope: Literal["not_yet_reached_broker"]
    required_cash_primary: Literal["preview_estimated_value_plus_fee"]
    required_cash_fallback: Literal["quantity_times_limit_price"]
    broker_orderable_unavailable_or_error: Literal["FAIL_CLOSED"]
    cancel_proposal_cash_reservation: Literal[
        "KEEP_RESERVED_UNTIL_BROKER_TERMINAL_CONFIRMATION"
    ]


class SupportReserveNetFillTriagePolicy(BaseModel):
    """ROB-755 consumer contract; no broker mutation is enabled here."""

    model_config = ConfigDict(extra="forbid")

    on_first_confirmed_fill: Literal["FREEZE_NEW_SUBMITS"]
    cancellation_mode: Literal["PROPOSAL_REQUIRES_APPROVAL"]
    broker_cancel_confirmation_required_before_releasing_cash: Literal[True]
    same_session_rearm: Literal[False]
    unknown_or_ambiguous_order_state: Literal["KEEP_RESERVED_AND_BLOCK"]
    burst_key: list[str]

    @field_validator("burst_key")
    @classmethod
    def validate_burst_key(cls, value: list[str]) -> list[str]:
        required = ["broker_account_id", "currency", "market_session"]
        if value != required:
            raise ValueError(f"burst_key must be exactly {required}")
        return value


class SupportReserveNetAddCandidatePolicy(BaseModel):
    """Averaging-down feasibility contract for the reserve-net tier."""

    model_config = ConfigDict(extra="forbid")

    r931_review_required: Literal["PASS"]
    r931_review_max_age_days: Literal[7]
    policy_table_max_age_hours: Literal[36]
    k_used: float
    sizing_price: Literal["proposed_limit_price"]
    a_limit_lte_zero: Literal["NO_ORDER"]
    partial_A_limit_fill: Literal["FORBIDDEN"]
    # §136차 (2026-08-21): 1 → 2 — SOL·XRP 같은 회차 동시 add 허용.
    # 자격 게이트(R-931 PASS·지지 앵커·A_limit>0·심볼당 1회/버전) 불변.
    max_add_symbols_per_market: Literal[2]
    max_reserve_net_add_fills_per_symbol_per_policy_version: Literal[1]
    same_day_rearm_after_fill: Literal[False]
    crash_day_averaging_exemption: Literal[False]

    @field_validator("k_used")
    @classmethod
    def validate_k_used(cls, value: float) -> float:
        # §136차 검토: k는 평단 개선 목표 파라미터(새 평단 ≤ 제안가×(1+k)) —
        # 키우면 A_limit≤0(NO_ORDER)이 쉬워져 물타기 확대와 정반대로 작동한다.
        # 그래서 0.10 유지가 §136차의 결론이다.
        if value != 0.10:
            raise ValueError("k_used must be 0.10")
        return value


class SupportReserveNetPriorityRules(BaseModel):
    """Deterministic allocation order for the constrained reserve-net slots.

    This remains a consumer contract only. A later authorized consumer must use
    this order when selecting among otherwise eligible candidates.
    """

    model_config = ConfigDict(extra="forbid")

    allocation_order: list[str]
    same_symbol_active_or_resting: Literal["DEDUPE_FIRST"]
    first_slot: Literal["ELIGIBLE_NEW_CANDIDATE_FIRST"]
    add_candidate_rank: Literal["SECONDARY_CANDIDATE_POOL"]
    add_candidate_r931_review_required: Literal["PASS"]
    add_candidate_a_limit_10: Literal["FULLY_SATISFIED"]
    max_add_symbols_per_market: Literal[2]
    same_intent_class_sort_order: list[str]
    exact_tie_break: Literal["NEW_BEFORE_ADD"]

    @field_validator("allocation_order")
    @classmethod
    def validate_allocation_order(cls, value: list[str]) -> list[str]:
        required = [
            "dedupe_active_or_resting_same_symbol",
            "first_slot_eligible_new_candidate",
            "add_secondary_pool_only_after_r931_pass_and_full_a_limit_10",
        ]
        if value != required:
            raise ValueError(f"allocation_order must be exactly {required}")
        return value

    @field_validator("same_intent_class_sort_order")
    @classmethod
    def validate_same_intent_class_sort_order(cls, value: list[str]) -> list[str]:
        required = [
            "support_strength_desc",
            "independent_support_source_count_desc",
            "honest_upside_pct_desc",
            "post_fill_sector_increase_asc",
            "required_cash_asc",
        ]
        if value != required:
            raise ValueError(f"same_intent_class_sort_order must be exactly {required}")
        return value


class SupportReserveNetProhibitions(BaseModel):
    """One-to-one encoding of the eight §Q4 prohibitions."""

    model_config = ConfigDict(extra="forbid")

    no_new_add_or_deep_limit_rung_overlap: Literal[True]
    aggregate_active_buy_by_beneficial_owner_across_accounts: Literal[True]
    fresh_cost_basis_quantity_and_A_limit_before_next_day_reissue: Literal[True]
    partial_A_limit_fill: Literal["FORBIDDEN"]
    candidate_zero_runtime_gate_relaxation: Literal["FORBIDDEN"]
    crash_day_averaging_exemption: Literal[False]
    cancel_proposal_is_not_broker_cancellation: Literal[True]
    unconfirmed_cancel_keeps_required_cash_reserved: Literal[True]
    market_order: Literal["FORBIDDEN"]
    gtc: Literal["FORBIDDEN"]
    multi_rung: Literal["FORBIDDEN"]
    daily_regeneration: Literal["REQUIRED"]


class SupportReserveNetDecisionRule(BaseModel):
    """Operator-owned support reserve net contract (operator §45/§46).

    It is intentionally a policy/consumer contract only.  It does not route a
    proposal, write a ledger row, invoke an MCP tool, or mutate a broker.
    """

    model_config = ConfigDict(extra="forbid")

    lanes: list[Literal["buy"]]
    semantics: str
    regular_discovery_precedence: Literal[True]
    eligible_only_when_regular_gate_failure: Literal["RSI_ONLY"]
    rsi_gate: Literal["omitted_for_this_tier_only"]
    support_strength_min: Literal["moderate"]
    independent_support_source_count_min: Literal[2]
    independent_support_source_families: list[str]
    support_within_current_pct_max: Literal[8]
    honest_upside_pct_min: Literal[40]
    honest_upside_reference: Literal["decision_time_current_price"]
    discount_below_support_pct_range: list[int]
    final_limit_distance_from_current_pct_range: list[int]
    anchor_price_formula: Literal["tick_floor(S × (1-d))"]
    final_limit_distance_out_of_range: Literal["EXCLUDE"]
    order_type: Literal["limit"]
    tif: Literal["DAY"]
    all_pending_buy_required_cash_hard_cap_pct: Literal[90]
    tier_armed_required_cash_cap_pct: Literal[50]
    max_owned_or_open_symbols_per_market: Literal[2]
    # §136차 (2026-08-21): the symbol cap bounds NEW-entry spread. An add to
    # an already-owned lot does not grow the symbol count, so it is exempt —
    # the 2026-08-21 20:20 crypto session measured this cap (5 held symbols
    # > 2) blocking every A(k) add, which was never the cap's intent.
    owned_symbol_add_exempt_from_symbol_cap: Literal[True]
    max_active_orders_per_symbol: Literal[1]
    max_symbols_per_sector_cluster: Literal[1]
    unknown_sector: Literal["INELIGIBLE"]
    auto_submit_notional: SupportReserveNetAutoSubmitNotional
    larger_notional_within_existing_band: Literal["HUMAN_APPROVAL_REQUIRED"]
    daily_auto_cap_includes_all_buy_tiers: Literal[True]
    cash_reservation: SupportReserveNetCashReservation
    fill_triage: SupportReserveNetFillTriagePolicy
    add_candidate: SupportReserveNetAddCandidatePolicy
    priority_rules: SupportReserveNetPriorityRules
    prohibitions: SupportReserveNetProhibitions
    toss_live_approval: Literal["HUMAN_APPROVAL_REQUIRED_UNTIL_VETO_WIRING"]

    @field_validator("lanes")
    @classmethod
    def validate_buy_lane_only(
        cls, value: list[Literal["buy"]]
    ) -> list[Literal["buy"]]:
        if value != ["buy"]:
            raise ValueError("support_reserve_net applies to the buy lane only")
        return value

    @field_validator("independent_support_source_families")
    @classmethod
    def validate_independent_support_families(cls, value: list[str]) -> list[str]:
        required = ["fib", "bb_lower", "volume_profile"]
        if value != required:
            raise ValueError(
                f"independent_support_source_families must be exactly {required}"
            )
        return value

    @field_validator("discount_below_support_pct_range")
    @classmethod
    def validate_discount_below_support_range(cls, value: list[int]) -> list[int]:
        if value != [5, 10]:
            raise ValueError("discount_below_support_pct_range must be [5, 10]")
        return value

    @field_validator("final_limit_distance_from_current_pct_range")
    @classmethod
    def validate_final_distance_range(cls, value: list[int]) -> list[int]:
        if value != [-15, -5]:
            raise ValueError(
                "final_limit_distance_from_current_pct_range must be [-15, -5]"
            )
        return value


class SingleShareExitScope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    markets: list[Literal["kr"]]
    brokers: list[KrBroker]
    required_broker_inventory: list[KrBroker]
    order_routable_required: Literal[True]

    @model_validator(mode="after")
    def validate_kis_toss_scope(self) -> SingleShareExitScope:
        required = {"kis", "toss"}
        if set(self.brokers) != required or len(self.brokers) != len(required):
            raise ValueError("brokers must contain exactly kis and toss")
        if set(self.required_broker_inventory) != required or len(
            self.required_broker_inventory
        ) != len(required):
            raise ValueError(
                "required_broker_inventory must contain exactly kis and toss"
            )
        return self


class SingleShareResistanceSourceFamilies(BaseModel):
    model_config = ConfigDict(extra="forbid")

    volume_profile_exact: list[str]
    fibonacci_prefixes: list[str]
    bollinger_prefixes: list[str]


class SingleShareExitConditions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbol_routable_sellable_quantity_eq: Literal[1]
    profit_pct_min: float = Field(ge=0)
    resistance_reference_required: Literal[True]
    resistance_strength_min: Literal["strong"]
    resistance_distance_pct_min_exclusive: float = Field(ge=0, le=100)
    resistance_distance_pct_max: float = Field(ge=0, le=100)
    resistance_source_family_min: int = Field(ge=2)
    resistance_source_families: SingleShareResistanceSourceFamilies
    quote_max_age_seconds: int = Field(gt=0)
    resistance_max_age_seconds: int = Field(gt=0)
    holdings_max_age_seconds: int = Field(gt=0)
    open_orders_max_age_seconds: int = Field(gt=0)
    open_actions_max_age_seconds: int = Field(gt=0)
    captured_at_max_age_seconds: int = Field(gt=0)
    snapshot_max_skew_seconds: int = Field(gt=0)
    required_completed_bar_market: Literal["XKRX"]
    min_sell_price_multiple_policy_key: Literal["sell.loss_guard_min_multiple"]
    same_symbol_open_orders_max: Literal[0]
    unresolved_open_actions_max: Literal[0]
    loss_state_uses_existing_path: Literal["loss_cut_only"]

    @model_validator(mode="after")
    def validate_resistance_band(self) -> SingleShareExitConditions:
        if (
            self.resistance_distance_pct_max
            <= self.resistance_distance_pct_min_exclusive
        ):
            raise ValueError("resistance distance max must exceed exclusive min")
        return self


class SingleShareExitProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["full_exit_at_far_resistance"]
    sizing: Literal["full_account_lot_exit"]
    approval: Literal["telegram_manual"]
    auto_approve: Literal[False]
    execution: Literal["proposal_only"]


class SingleShareExitDecisionRule(BaseModel):
    """Deprecated general fallback retained as a KR shadow/replay policy.

    This rule intentionally has a distinct shape from the tiered trim rule:
    ``sell.trim_preplace`` now includes one-share positions for a full-exit
    advisory review, while this legacy path can only classify the narrower KR
    far-resistance shadow cohort while ``proposal_enabled`` is false. Its
    candidate metadata is manual-approval-only for a separately authorized
    future activation; this schema never enables an order.
    """

    model_config = ConfigDict(extra="forbid")

    lanes: list[Literal["sell"]]
    semantics: str
    activation_state: Literal["shadow"]
    proposal_enabled: Literal[False]
    scope: SingleShareExitScope
    conditions: SingleShareExitConditions
    proposal: SingleShareExitProposal
    threshold_status: Literal["provisional"]
    operator_approval_required: Literal[True]
    recalibration_note: str


class PolicyRecoveryCondition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    metric: str
    sources: list[str]
    operator: PolicyComparison | None
    threshold: int | float | None
    unit: str
    # Optional freshness envelope (task-792 C1): the reader must date its
    # observation, and a reading older than this many seconds is ``stale``
    # rather than trusted — under the gate's missing/stale rule that resolves
    # to hold, never an inferred miss.
    stale_after_seconds: int | None = Field(default=None, gt=0)
    semantics: str


# task-792 C1 — the live sizing-coefficient vocabulary. Experimental mock
# coefficients cannot be declared on the live policy.
_LIVE_MARKET_STATE_COEFFICIENTS = frozenset({0.0, 0.5, 1.0})


class PolicyMarketStateCoefficient(BaseModel):
    """task-792 C1 — the crypto recovery gate's single sizing coefficient.

    ``by_met_count`` maps the number of met gate conditions to the multiplier
    applied to crypto new-entry notional. The value vocabulary is exactly
    {0.0, 0.5, 1.0} — enforced by the validator, since ``Literal`` does not
    admit float members.
    """

    model_config = ConfigDict(extra="forbid")

    applies_to: str
    by_met_count: dict[int, float]
    on_missing_or_stale_input: Literal["hold"]
    fixed_at: Literal["episode_first_order"]

    @model_validator(mode="after")
    def _coefficients_stay_in_the_live_vocabulary(
        self,
    ) -> PolicyMarketStateCoefficient:
        invalid = [
            value
            for value in self.by_met_count.values()
            if value not in _LIVE_MARKET_STATE_COEFFICIENTS
        ]
        if invalid:
            raise ValueError(
                "size_coefficient.by_met_count values must come from the live "
                f"vocabulary {{0.0, 0.5, 1.0}}; got {invalid}"
            )
        return self


class PolicyRecoveryGate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lanes: list[Lane]
    advisory: bool
    semantics: str
    min_conditions_met: int
    of: int
    missing_or_null_threshold: str
    size_coefficient: PolicyMarketStateCoefficient
    conditions: list[PolicyRecoveryCondition]
    advisory_context: list[PolicyRecoveryCondition] = Field(default_factory=list)

    @model_validator(mode="after")
    def _size_coefficient_covers_every_met_count(self) -> PolicyRecoveryGate:
        expected = set(range(self.of + 1))
        if set(self.size_coefficient.by_met_count) != expected:
            raise ValueError(
                "size_coefficient.by_met_count must name every met count "
                f"0..{self.of}; got {sorted(self.size_coefficient.by_met_count)}"
            )
        ordered = [
            self.size_coefficient.by_met_count[count] for count in sorted(expected)
        ]
        if any(
            later < earlier
            for earlier, later in zip(ordered, ordered[1:], strict=False)
        ):
            raise ValueError(
                "size_coefficient.by_met_count must be non-decreasing in the "
                "met count — a weaker market state may not carry a larger "
                "coefficient"
            )
        if self.size_coefficient.by_met_count != {0: 0.0, 1: 0.5, 2: 1.0}:
            raise ValueError(
                "size_coefficient.by_met_count must be exactly "
                "{0: 0.0, 1: 0.5, 2: 1.0} for C1"
            )
        return self


class PolicySupportResistanceRule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lanes: list[Lane]
    advisory: bool
    semantics: str
    selection_rule: str
    source_priority: list[str]
    confluence_examples: list[list[str]]


class PolicyNoChasingRule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    lanes: list[Lane]
    advisory: bool
    semantics: str
    daily_change_pct_threshold: float | None
    min_trade_value_24h_krw: int | None
    criteria: list[str]
    follow_up: str


class PreplannedSupportLadderPolicy(BaseModel):
    """ROB-1289 — advisory support-ladder planning contract."""

    model_config = ConfigDict(extra="forbid")

    lanes: list[Literal["buy"]]
    semantics: str
    enabled: bool
    eligibility: Literal["standard_buy_gates_pass"]
    rungs_max: Literal[2]
    per_rung_notional_multiplier: Annotated[float, Field(ge=0.5, le=0.5)]
    crash_day_behavior: Literal["keep"]


class CryptoMarketRules(BaseModel):
    model_config = ConfigDict(extra="forbid")

    recovery_gate: PolicyRecoveryGate
    support_resistance: PolicySupportResistanceRule
    no_chasing: PolicyNoChasingRule


class PolicyAuthority(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scope: str
    governs: str
    does_not_govern: list[str]


class PosturePolicy(BaseModel):
    """ROB-1106 stage-1 feature gate and five-state shadow contract.

    Only ``shadow`` is accepted in this stage. Later pilot/live modes need
    separate authorization and implementation rather than silently widening
    this schema.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    mode: Literal["shadow"]
    states: list[PostureStateName]
    policy_stamp_required: Literal[True]

    @field_validator("states")
    @classmethod
    def validate_exact_five_states(
        cls, value: list[PostureStateName]
    ) -> list[PostureStateName]:
        required = {
            "RESTING",
            "CONDITIONAL",
            "ARMED_DEFERRED",
            "DISARMED",
            "EXPIRED_REARMABLE",
        }
        if len(value) != len(required) or set(value) != required:
            raise ValueError(
                "posture.states must contain exactly the five posture-v1 states"
            )
        return value


class OrderProposalAutoApprovePolicy(BaseModel):
    """Default-off resting-order auto-approval thresholds (ROB-871).

    Caps are denominated in each market's settlement currency: KRW for KR
    equities and crypto, USD for US equities.

    ``breakeven_band_pct`` and ``round_trip_cost_bps`` are the operator-owned
    inputs to the expanded classification (see
    ``order_proposals/auto_approve.py``). They are optional so a deployment
    pinned to an older YAML still loads; the defaults are the same conservative
    values the code floor enforces, and the code floor means a policy edit can
    only ever make the profit-take classification *narrower*, never wider.
    """

    model_config = ConfigDict(extra="forbid")

    min_distance_pct: float = Field(gt=0, le=100)
    per_order_cap: dict[Market, float]
    daily_cap: dict[Market, float]
    breakeven_band_pct: float = Field(default=1.0, gt=0, le=100)
    round_trip_cost_bps: dict[Market, float] = Field(
        default_factory=lambda: {"kr": 47.4, "us": 90.0, "crypto": 10.0}
    )

    @field_validator("per_order_cap", "daily_cap")
    @classmethod
    def validate_market_caps(cls, value: dict[Market, float]) -> dict[Market, float]:
        required = {"kr", "us", "crypto"}
        if set(value) != required:
            raise ValueError(f"market caps must contain exactly {sorted(required)}")
        if any(cap <= 0 for cap in value.values()):
            raise ValueError("market caps must be positive")
        return value

    @field_validator("round_trip_cost_bps")
    @classmethod
    def validate_round_trip_cost(
        cls, value: dict[Market, float]
    ) -> dict[Market, float]:
        required = {"kr", "us", "crypto"}
        if set(value) != required:
            raise ValueError(
                f"round_trip_cost_bps must contain exactly {sorted(required)}"
            )
        if any(bps < 0 for bps in value.values()):
            raise ValueError("round_trip_cost_bps must be non-negative")
        return value

    @model_validator(mode="after")
    def validate_daily_caps(self) -> OrderProposalAutoApprovePolicy:
        if any(
            self.daily_cap[market] < per_order
            for market, per_order in self.per_order_cap.items()
        ):
            raise ValueError("daily cap must be at least the per-order cap")
        return self


TossLiveUsSession = Literal["pre", "regular", "post"]
# Canonical order; the approval-window policy stamp hashes this order, so a
# YAML list written in any order yields the same stamp.
TOSS_LIVE_US_SESSION_ORDER: tuple[TossLiveUsSession, ...] = ("pre", "regular", "post")
TOSS_LIVE_US_DEFAULT_SESSIONS: tuple[TossLiveUsSession, ...] = ("regular",)


class OrderProposalApprovalWindowPolicy(BaseModel):
    """#1116 — Toss US session capability for the order-proposal window.

    ``toss_live_us_sessions`` lists the Toss US sessions in which a
    ``toss_live``/``equity_us`` place proposal may pass the approval window.
    The default ``[regular]`` is the pre-#1116 hardcoded behaviour. ``day``
    (the Toss day market) is not in the vocabulary, and ``regular`` is always
    required, so the key can only add ``pre``/``post`` on top of regular.
    Outside regular only integer-quantity LIMIT orders pass; see
    ``order_proposals/approval_window.py``.
    """

    model_config = ConfigDict(extra="forbid")

    toss_live_us_sessions: tuple[TossLiveUsSession, ...] = Field(
        default=TOSS_LIVE_US_DEFAULT_SESSIONS
    )

    @field_validator("toss_live_us_sessions")
    @classmethod
    def validate_toss_live_us_sessions(
        cls, value: tuple[TossLiveUsSession, ...]
    ) -> tuple[TossLiveUsSession, ...]:
        if len(set(value)) != len(value):
            raise ValueError("toss_live_us_sessions must not repeat a session")
        if "regular" not in value:
            raise ValueError("toss_live_us_sessions must include regular")
        return tuple(
            session for session in TOSS_LIVE_US_SESSION_ORDER if session in value
        )


class OrderProposalsPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    auto_approve: OrderProposalAutoApprovePolicy
    approval_window: OrderProposalApprovalWindowPolicy = Field(
        default_factory=OrderProposalApprovalWindowPolicy
    )


class CrashDayTrigger(BaseModel):
    """ROB-932 — gap-only trigger. Intraday crashes (e.g. 2026-07-13: gap
    -0.8% -> intraday -9.8%) are NOT covered by this trigger; that gap is a
    documented limitation, not an oversight."""

    model_config = ConfigDict(extra="forbid")

    index_symbol: str
    index_gap_pct_max: float


class CrashDayNewEntryHoldExceptionRequirements(BaseModel):
    """ROB-1289 — every regular buy gate remains mandatory."""

    model_config = ConfigDict(extra="forbid")

    standard_buy_gates: Literal["all_pass_including_support_quality"]
    support_quality: Literal["required"]
    price_zone: Literal["strong_support"]
    gate_relaxation: Literal["none"]


class CrashDayNewEntryHoldExceptionSizing(BaseModel):
    model_config = ConfigDict(extra="forbid")

    per_symbol_notional_multiplier: Annotated[float, Field(ge=0.5, le=0.5)]
    max_new_symbols: Literal[1]


class CrashDayNewEntryHoldException(BaseModel):
    """ROB-1289 — advisory conditional release of a crash-day full hold."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool
    requires: CrashDayNewEntryHoldExceptionRequirements
    sizing: CrashDayNewEntryHoldExceptionSizing
    semantics: str


class CrashDayActions(BaseModel):
    """ROB-932/1289 — advisory only, no code enforcement."""

    model_config = ConfigDict(extra="forbid")

    new_entry_hold: bool
    new_entry_hold_exception: CrashDayNewEntryHoldException
    deep_rung_reprice_to_band_floor: bool
    profit_trim_marketable_allowed: bool
    defensive_brief_cross_check: bool


class CrashDayPolicy(BaseModel):
    """ROB-932 — crash-day advisory playbook. Not enforced in code; a
    cross-check reference for judgment only. defensive_trim execution support
    is out of scope for this PR."""

    model_config = ConfigDict(extra="forbid")

    trigger: CrashDayTrigger
    actions: CrashDayActions


class CashProxyPolicy(BaseModel):
    """§S177 — closed cash-equivalent funding-sale policy record.

    The roster and numerical boundaries intentionally remain code constants;
    this document records their source and the operational contract without
    creating a mutable policy-loader path to widen them.
    """

    model_config = ConfigDict(extra="forbid")

    semantics: str
    symbol_source: str
    symbol_list_duplicated_here: Literal[False]
    exit_intent: Literal["cash_funding"]
    exempt_gates: list[str]
    exempt_gate_conditions_all_required: list[str]
    parking_auto_approve_mode_independent: Literal[True]
    parking_auto_approve_mode_independence_reason: str
    operator_ratification: Literal["2026-09-07 운영자 결정 B′"]
    required_evidence: list[str]
    quantity_cap_formula: Literal["ceil(funding_target.required / current_price) + 1"]
    quantity_cap_tranche_slack_units: Literal[1]
    cumulative_cap_source: str
    auto_approve: Literal["allowed_within_boundaries"]
    over_boundary_disposition: Literal["demote_to_human_approval"]
    cross_currency_funding: Literal["forbidden"]
    source: Literal["operator_input_2026-09-07"]


class FxPreferentialKisPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    preferential_rate_pct: int
    applies_to: Literal["fx_spread_only"]


class FxPreferentialTossPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    preferential_rate_pct: int
    note: str
    conversion_hours: str
    quote_refresh_seconds: int


class FxPreferentialPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kis: FxPreferentialKisPolicy
    toss: FxPreferentialTossPolicy
    preferential_window_kst: str
    preferential_window_calendar: str
    source: Literal["operator_input_2026-09-07"]


class FxThetaPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    krw_to_usd_min_usd: int
    usd_to_krw_min_krw: int
    derivation: str


class FxBpsPairPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    toss_bps: float
    kis_bps: float


class FxComputedAccountPriorityPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    conversion_only: FxBpsPairPolicy
    commission_inclusive: FxBpsPairPolicy
    flip_threshold: str
    withdrawn_claim: str


class FxAccountPriorityPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order: list[Literal["toss", "kis"]]
    basis: str
    computed_2026_09_07: FxComputedAccountPriorityPolicy
    input_provenance_warning: str
    cross_account_funding: str


class FxZBandPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    window_business_days: int
    krw_to_usd_z_max: float
    usd_to_krw_z_min: float
    timing_enabled: Literal[False]
    timing_disabled_reason: str


class FxAutomationPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    alert_only: Literal[True]


class FxConversionRulesPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    theta_fx: FxThetaPolicy
    account_priority: FxAccountPriorityPolicy
    z_band: FxZBandPolicy
    automation: FxAutomationPolicy
    source: Literal["operator_input_2026-09-07"]


class FxPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fx_preferential: FxPreferentialPolicy
    fx_conversion_rules: FxConversionRulesPolicy


class UserStance(BaseModel):
    """ROB-948 — user investment-stance advisory. Cited by session judgment
    (upside/downside weighting) alongside other advisory context; does not
    override fail-closed risk guards (loss-cut sizing, ladder guards) in
    code. Same advisory-only pattern as ROB-932 crash_day."""

    model_config = ConfigDict(extra="forbid")

    id: str
    stance: str
    implications: list[str]
    risk_scenario: str
    review_condition: str
    review_date: str

    @field_validator("review_date")
    @classmethod
    def validate_review_date_parses(cls, value: str) -> str:
        date.fromisoformat(value)
        return value


class CashYieldBracket(BaseModel):
    model_config = ConfigDict(extra="forbid")

    up_to_amount: float | int | None
    annual_pct: float | int

    @model_validator(mode="after")
    def validate_non_negative_values(self) -> CashYieldBracket:
        if self.annual_pct < 0:
            raise ValueError("cash yield annual_pct must be greater than or equal to 0")
        if self.up_to_amount is not None and self.up_to_amount <= 0:
            raise ValueError(
                "cash yield closed bracket up_to_amount must be greater than 0"
            )
        return self


class CashYieldAccount(BaseModel):
    model_config = ConfigDict(extra="forbid")

    currency: Literal["KRW", "USD"]
    tier_basis: Literal["marginal", "flat"]
    brackets: list[CashYieldBracket]

    @model_validator(mode="after")
    def validate_brackets(self) -> CashYieldAccount:
        if not self.brackets:
            raise ValueError("cash yield brackets must not be empty")

        open_indexes = [
            index
            for index, bracket in enumerate(self.brackets)
            if bracket.up_to_amount is None
        ]
        if len(open_indexes) != 1:
            raise ValueError(
                "cash yield brackets must contain exactly one open-ended bracket"
            )
        if open_indexes[0] != len(self.brackets) - 1:
            raise ValueError("cash yield open-ended bracket must be last")

        closed_amounts = [
            bracket.up_to_amount
            for bracket in self.brackets
            if bracket.up_to_amount is not None
        ]
        if any(
            current <= previous
            for previous, current in zip(
                closed_amounts, closed_amounts[1:], strict=False
            )
        ):
            raise ValueError(
                "cash yield closed bracket up_to_amount values must be strictly increasing"
            )

        if self.tier_basis == "flat" and (
            len(self.brackets) != 1 or self.brackets[0].up_to_amount is not None
        ):
            raise ValueError(
                "flat cash yield account must have exactly one open-ended bracket"
            )
        return self


class CashYieldsPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: str
    basis: str
    tax_treatment: str
    accounts: dict[str, CashYieldAccount]


class TransferCostRoute(BaseModel):
    model_config = ConfigDict(extra="forbid")

    from_account: str
    to_account: str
    currency: Literal["KRW", "USD"]
    fee_basis: Literal["flat"]
    fee_amount: float | int
    lead_time: str

    @model_validator(mode="after")
    def validate_non_negative_fee_amount(self) -> TransferCostRoute:
        if self.fee_amount < 0:
            raise ValueError(
                "transfer cost fee_amount must be greater than or equal to 0"
            )
        return self


class TransferCostsPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: str
    routes: dict[str, TransferCostRoute]


class KrTradingSessionWindow(BaseModel):
    """#876 — one KR session window. ``matching``/``price_band``/
    ``instruments``/``exclusions`` are optional descriptive fields only
    asserted for the KRX after-market row."""

    model_config = ConfigDict(extra="forbid")

    open_kst: Annotated[str, Field(pattern=r"^\d{2}:\d{2}$")]
    close_kst: Annotated[str, Field(pattern=r"^\d{2}:\d{2}$")]
    matching: str | None = None
    price_band: str | None = None
    instruments: str | None = None
    exclusions: str | None = None


class KrTradingSessionsPolicy(BaseModel):
    """#876 — advisory KR session-window reference table. No gate, cap, or
    order path reads it; it exists so sessions stop re-deriving the
    post-2026-09-14 after-market boundaries from memory."""

    model_config = ConfigDict(extra="forbid")

    source: str
    semantics: str
    sessions: dict[str, KrTradingSessionWindow]

    @model_validator(mode="after")
    def validate_required_session_windows(self) -> KrTradingSessionsPolicy:
        required = {
            "nxt_premarket": ("08:00", "08:50"),
            "nxt_after": ("15:30", "20:00"),
            "krx_after_market": ("16:00", "20:00"),
        }
        for name, (open_kst, close_kst) in required.items():
            window = self.sessions.get(name)
            if window is None:
                raise ValueError(f"kr_trading_sessions must declare session {name!r}")
            if window.open_kst != open_kst or window.close_kst != close_kst:
                raise ValueError(
                    f"kr_trading_sessions.{name} must be {open_kst}-{close_kst} KST"
                )
        krx = self.sessions["krx_after_market"]
        if krx.matching != "continuous":
            raise ValueError(
                "kr_trading_sessions.krx_after_market must declare matching: continuous"
            )
        if krx.price_band != "±30% of the same-day base price":
            raise ValueError(
                "kr_trading_sessions.krx_after_market must declare the ±30% "
                "same-day-base price band"
            )
        return self


class MechanicalLossCutDefaultStop(BaseModel):
    """ROB-1460 — how a plan's stop is computed when the buyer states none.

    ``basis`` picks one formula, so the other formula's keys do nothing. With
    ``pct_floor``, the ``support_*`` and ``sma_atr_*`` keys are unused.

    ``floor_pct`` is also the maximum width: a support or volatility stop is
    never placed further below the reference price than this floor. It is a stop
    distance, not a limit on the realized loss.

    ``sma_atr_*`` is a simple mean of true range, not Wilder smoothing.
    """

    model_config = ConfigDict(extra="forbid")

    basis: Literal["pct_floor", "support", "volatility"]
    floor_pct: float = Field(gt=0, lt=100)
    support_lookback_sessions: int = Field(ge=5, le=250)
    support_buffer_pct: float = Field(ge=0, lt=100)
    sma_atr_sessions: int = Field(ge=2, le=100)
    sma_atr_multiple: float = Field(gt=0, le=20)


class MechanicalLossCutTrigger(BaseModel):
    """ROB-1460 — the price-action condition on a lot's recorded stop.

    Every family requires a completed close below the plan's stop. Every family
    also applies ``unrealized_floor_pct`` and refuses a lot whose close is above
    the close ``rising_compare_sessions_ago`` ago, so an underwater lot that is
    recovering is not cut. That is one comparison with one earlier close, not a
    count of rising sessions.

    ``family`` picks one extra condition. With ``plan_stop_close``, the
    ``n_day_low_sessions`` and ``trailing_*`` keys are unused.
    """

    model_config = ConfigDict(extra="forbid")

    family: Literal[
        "plan_stop_close",
        "plan_stop_and_n_day_low",
        "plan_stop_and_trailing_drop",
    ]
    unrealized_floor_pct: float = Field(lt=0, gt=-100)
    rising_compare_sessions_ago: int = Field(ge=1, le=60)
    n_day_low_sessions: int = Field(ge=2, le=250)
    trailing_drop_pct: float = Field(gt=0, lt=100)
    trailing_lookback_sessions: int = Field(ge=2, le=250)


class MechanicalLossCutOrder(BaseModel):
    """ROB-1460 — limit style for a would-sell decision."""

    model_config = ConfigDict(extra="forbid")

    max_slippage_pct: float = Field(gt=0, lt=100)
    max_lot_fraction: float = Field(gt=0, le=1)


class MechanicalLossCutMarket(BaseModel):
    """ROB-1460 — one market's parameters.

    ``thresholds_confirmed`` stays false until the operator accepts values, and
    the live path refuses a market whose thresholds are unconfirmed. Shadow
    evaluation runs on provisional values because it sends nothing.

    ``cooldown_sessions`` only holds back the lot's next decision. It is not a
    wait before buying again, a maximum holding period, or a retry timer.

    ``stop_after_add: keep`` holds the stop price, but money at risk still grows
    with the added quantity.
    """

    model_config = ConfigDict(extra="forbid")

    thresholds_confirmed: bool
    default_stop: MechanicalLossCutDefaultStop
    stop_after_add: Literal["keep", "recompute_from_average"]
    trigger: MechanicalLossCutTrigger
    order: MechanicalLossCutOrder
    cooldown_sessions: int = Field(ge=0, le=60)
    live_include_backfilled: bool


class MechanicalLossCutPolicy(BaseModel):
    """ROB-1460 — parameters only. No switch lives in this document.

    The live switch, market allowlist and account allowlist are settings that
    default off. Editing this block cannot start an automatic sell.
    """

    model_config = ConfigDict(extra="forbid")

    parameter_source: str = Field(min_length=1)
    markets: dict[Market, MechanicalLossCutMarket]

    @model_validator(mode="after")
    def validate_every_market_is_declared(self) -> MechanicalLossCutPolicy:
        expected = {"kr", "us", "crypto"}
        if set(self.markets) != expected:
            raise ValueError(
                f"mechanical_loss_cut.markets must declare exactly {sorted(expected)}"
            )
        return self


class DailyPlanPolicy(BaseModel):
    """5750 T0 — KR daily-plan v0 parameters. Nothing reads this block yet.

    ``no_add_floor_pct`` is the KR-only add block: a held lot whose unrealized
    P&L is at or below this percentage cannot take an add. It is a fixed
    pre-registered constant, separate from the provisional mechanical loss-cut
    floor, and the two are never merged.

    ``max_adopt`` is the daily cap on adopted rows, ``judged_top_n`` the
    number of candidates the session re-judges, and ``carry_max_sessions`` the
    number of sessions a carried row may stay before it leaves the pool.
    """

    model_config = ConfigDict(extra="forbid")

    add_on_estimated_loss_budget_pct: float = Field(gt=0, le=100, strict=True)
    no_add_floor_pct: float = Field(lt=0, gt=-100)
    max_adopt: int = Field(ge=1, le=100)
    judged_top_n: int = Field(ge=1, le=200)
    carry_max_sessions: int = Field(ge=1, le=60)
    # hk 6981: markets whose plan heads are created ``executable``. The single
    # source of a day's mode; no request or CLI chooses it. Empty by default,
    # so enabling a market is an operator PR to the policy file.
    executable_markets: frozenset[Market] = frozenset()


class AutonomousSpreadGatePolicy(BaseModel):
    """hk 7118 — spread gate (basis points) for autonomous orders (6939 I11).

    Every value must be a finite positive number. The whole section is
    optional: while it is absent the autonomous decision refuses.
    """

    model_config = ConfigDict(extra="forbid")

    regular: float = Field(gt=0, allow_inf_nan=False)
    extended: float = Field(gt=0, allow_inf_nan=False)
    upbit: float = Field(gt=0, allow_inf_nan=False)

    @field_validator("regular", "extended", "upbit", mode="before")
    @classmethod
    def reject_booleans(cls, value: object) -> object:
        # Lax float fields coerce true/false to 1.0/0.0; a boolean is not a limit.
        if isinstance(value, bool):
            raise ValueError("spread_gate_bp values must be numbers, not booleans")
        return value


class AutonomousOrdersPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    spread_gate_bp: AutonomousSpreadGatePolicy


class TradingPolicyDocument(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: str
    captured_as_of: str
    source: str
    authority: PolicyAuthority
    posture: PosturePolicy
    order_proposals: OrderProposalsPolicy
    cash_proxy: CashProxyPolicy
    fx: FxPolicy
    sector_clusters: dict[str, list[str]]
    thresholds: dict[str, PolicyThreshold]
    decision_rules: dict[
        str,
        PolicyDecisionRule
        | SingleShareExitDecisionRule
        | SupportReserveNetDecisionRule
        | PreplannedSupportLadderPolicy,
    ] = Field(default_factory=dict)
    market_rules: dict[Literal["crypto"], CryptoMarketRules]
    market_overrides: dict[Market, dict[str, ThresholdValue]]
    crash_day: CrashDayPolicy
    user_stances: list[UserStance]
    cash_yields: CashYieldsPolicy
    transfer_costs: TransferCostsPolicy
    kr_trading_sessions: KrTradingSessionsPolicy
    mechanical_loss_cut: MechanicalLossCutPolicy
    daily_plan: DailyPlanPolicy
    # hk 7118: optional; absent means the autonomous decision fails closed.
    autonomous_orders: AutonomousOrdersPolicy | None = None

    @model_validator(mode="after")
    def validate_mechanical_loss_cut_stays_inside_the_slip_band(
        self,
    ) -> TradingPolicyDocument:
        """ROB-1460 — sell.loss_cut_max_slip stays the outer bound.

        A wider setting here would produce limits the code-enforced preview
        guard rejects, so the document refuses it.
        """

        threshold = self.thresholds.get("sell.loss_cut_max_slip")
        if threshold is None or not isinstance(threshold.value, int | float):
            raise ValueError("sell.loss_cut_max_slip must stay a numeric threshold")
        limit_pct = float(threshold.value) * 100
        for market, params in self.mechanical_loss_cut.markets.items():
            if params.order.max_slippage_pct > limit_pct:
                raise ValueError(
                    f"mechanical_loss_cut.markets.{market}.order.max_slippage_pct "
                    "must not exceed sell.loss_cut_max_slip"
                )
        return self

    @model_validator(mode="after")
    def validate_broker_split_threshold_maps(self) -> TradingPolicyDocument:
        """#876 — dict values are reserved for the broker-split
        ``order.day_expiry_kst`` threshold. No other threshold key and no
        market override may carry an arbitrary map; the split itself must
        declare exactly the two live broker modes (a missing ``kis_live``
        ``to_confirm`` marker would silently read as a real expiry)."""

        allowed_modes = {"toss_live", "kis_live"}
        for key, threshold in self.thresholds.items():
            if not isinstance(threshold.value, dict):
                continue
            if key != "order.day_expiry_kst":
                raise ValueError(
                    f"thresholds.{key} must not hold a broker-map value; "
                    "dict values are reserved for order.day_expiry_kst"
                )
            if set(threshold.value) != allowed_modes:
                raise ValueError(
                    "order.day_expiry_kst must declare exactly "
                    f"{sorted(allowed_modes)}; got {sorted(threshold.value)}"
                )
        for market, overrides in self.market_overrides.items():
            for key, value in overrides.items():
                if not isinstance(value, dict):
                    continue
                if key != "order.day_expiry_kst":
                    raise ValueError(
                        f"market_overrides.{market}.{key} must not hold a "
                        "broker-map value; dict values are reserved for "
                        "order.day_expiry_kst"
                    )
                if set(value) != allowed_modes:
                    raise ValueError(
                        f"market_overrides.{market}.order.day_expiry_kst must "
                        f"declare exactly {sorted(allowed_modes)}; got "
                        f"{sorted(value)}"
                    )
        return self

    @model_validator(mode="after")
    def validate_s139_rule_keys_bind_their_tier_ids(self) -> TradingPolicyDocument:
        """A §139차 rule key must carry the tier id its validators key off.

        Removing the rule entirely is a sanctioned retirement (§139차 ⓒ is
        scored and retired on 2026-09-19); renaming its tier while keeping the
        key is not — that keeps the policy surface and drops every guard.
        """

        for key, tier_id in _S139_REQUIRED_TIER_IDS.items():
            rule = self.decision_rules.get(key)
            if rule is None:
                continue
            tier_ids = [tier.id for tier in getattr(rule, "tiers", [])]
            if not isinstance(rule, PolicyDecisionRule) or tier_id not in tier_ids:
                raise ValueError(
                    f"{key} must declare tier id {tier_id!r} so its §139차 "
                    f"validators run; got {tier_ids}"
                )
        return self

    @model_validator(mode="after")
    def validate_s177_rule_keys_bind_their_tier_ids(self) -> TradingPolicyDocument:
        """Same binding for §177차 — renaming a tier must not drop its pins.

        Unlike §139차 these three rules are NOT retired on a schedule, so a
        missing key means someone deleted the rule; that is still permitted
        (the loop skips ``None``), but keeping the key while renaming the tier
        is not.
        """

        for key, tier_id in _S177_REQUIRED_TIER_IDS.items():
            rule = self.decision_rules.get(key)
            if rule is None:
                continue
            tier_ids = [tier.id for tier in getattr(rule, "tiers", [])]
            if not isinstance(rule, PolicyDecisionRule) or tier_id not in tier_ids:
                raise ValueError(
                    f"{key} must declare tier id {tier_id!r} so its §177차 "
                    f"validators run; got {tier_ids}"
                )
        return self
