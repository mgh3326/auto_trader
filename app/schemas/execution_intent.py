"""ROB-1440 — versioned execution intent and child request contract (v1).

Python owns *what* may trade (an :class:`ExecutionIntentV1`: authorized, capped,
expiring). A mechanical executor owns *when and at what price* inside it and asks
for that with a child request. The design and wire contract are in
``docs/design/1440-intent-gateway-contract.md``.

v1 is KRX cash only, so quantity and price are whole shares and whole won. Exact
integers leave nothing for a broker layer to truncate and keep the cap arithmetic
exact.

v2 (hk 5441, ``docs/design/5438-go-execution-path.md`` §3) is the Upbit KRW
market. The account decides the field set: a v1 intent and its children are
unchanged byte for byte, and a v2 intent carries decimal quantities as strings
(at most eight places) so nothing is rounded on the way.
"""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal
from typing import Annotated, Any, Final, Literal
from uuid import UUID

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    model_validator,
)

from app.core.upbit_tick import is_on_upbit_krw_tick, upbit_krw_tick
from app.services.kis_mock_attribution import InvalidStrategy, validate_strategy

SCHEMA_VERSION: Final = 1
SCHEMA_VERSION_V2: Final = 2
SCHEMA_VERSION_V3: Final = 3
UPBIT_LIVE_ACCOUNT: Final = "upbit_live"

#: Equal to ``LOCKED_ENVELOPE.max_single_notional_krw``; a test pins the two.
#: One intent can never authorize more than one locked single-order notional.
MAX_INTENT_NOTIONAL_KRW: Final = 5_000_000
MAX_INTENT_QUANTITY: Final = 1_000_000
MAX_LIMIT_PRICE_KRW: Final = 10_000_000
MAX_SLIPPAGE_BPS: Final = 500
MAX_STRATEGY_LENGTH: Final = 128
#: hk 8217 stage-one order bound for the Toss live US level-plan path, in whole
#: USD cents (1,500 USD). One order is floor(cap / limit) whole shares, and a share
#: priced at or below the cap is always buyable with at least one — both follow
#: from ``max_quantity * limit_price_krw <= cap`` with a quantity of at least one.
#: The ``*_krw`` fields are shared with the KR path, whose unit is whole won, so a
#: Toss intent's unit here is cents. A test pins the literal.
TOSS_LIVE_STAGE_ONE_NOTIONAL_CENTS: Final = 150_000


def _attributable_strategy(value: str) -> str:
    """Refuse at authorization what the kis_mock attribution gate would refuse."""
    try:
        normalized = validate_strategy(value)
    except InvalidStrategy as exc:
        raise ValueError("strategy is blank or a placeholder") from exc
    # NFKC normalization can make the stored value longer than the raw input.
    if len(normalized) > MAX_STRATEGY_LENGTH:
        raise ValueError("strategy is too long after normalization")
    return normalized


_Reference = Annotated[
    str,
    StringConstraints(
        strict=True,
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]*$",
    ),
]
IdempotencyKey = Annotated[
    str,
    StringConstraints(
        strict=True,
        min_length=8,
        max_length=128,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]*$",
    ),
]
_KrxSymbol = Annotated[
    str,
    StringConstraints(strict=True, pattern=r"^[0-9][0-9A-Z]{5}$"),
]
_Strategy = Annotated[
    str,
    StringConstraints(strict=True, min_length=1, max_length=MAX_STRATEGY_LENGTH),
    AfterValidator(_attributable_strategy),
]
_Quantity = Annotated[StrictInt, Field(ge=1, le=MAX_INTENT_QUANTITY)]
_PriceKrw = Annotated[StrictInt, Field(ge=1, le=MAX_LIMIT_PRICE_KRW)]
#: A US equity symbol in the DB dot form (``BRK.B``, ``AAPL``), hk 8354.
_UsSymbol = Annotated[
    str,
    StringConstraints(strict=True, pattern=r"^[A-Z][A-Z0-9]{0,9}([.][A-Z0-9]{1,4})?$"),
]
_Position = Annotated[StrictInt, Field(ge=0, le=1_000_000_000)]


class _Contract(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class InventoryConstraint(_Contract):
    """The position the intent assumes and the range it may leave it in.

    ``min_position_after`` cannot go below zero, so an intent cannot authorize a
    short position.
    """

    position_at_authorization: _Position
    min_position_after: _Position
    max_position_after: _Position

    @model_validator(mode="after")
    def _range_is_ordered(self) -> InventoryConstraint:
        if self.min_position_after > self.max_position_after:
            raise ValueError("min_position_after exceeds max_position_after")
        return self


class ExecutionIntentV1(_Contract):
    schema_version: Literal[1]
    intent_id: UUID
    strategy: _Strategy
    account: Literal["kis_mock"]
    venue: Literal["krx"]
    symbol: _KrxSymbol
    side: Literal["buy", "sell"]
    max_quantity: _Quantity
    max_notional_krw: Annotated[StrictInt, Field(ge=1, le=MAX_INTENT_NOTIONAL_KRW)]
    limit_price_krw: _PriceKrw
    max_slippage_bps: Annotated[StrictInt, Field(ge=0, le=MAX_SLIPPAGE_BPS)]
    expires_at: AwareDatetime
    inventory: InventoryConstraint
    policy_version: _Reference
    model_version: _Reference | None = None
    authorization_ref: _Reference


_PlanAccountRef = Annotated[
    str, StringConstraints(strict=True, pattern=r"^(?:acct_[0-9a-f]{32}|[0-9a-f]{64})$")
]
_PlanText = Annotated[str, StringConstraints(strict=True, min_length=1, max_length=64)]


class PlanBinding(_Contract):
    """hk 6991 (design 6939 §1.3): the daily_plan row a v3 intent was issued from.

    ``row_key`` is the daily_plan row key ``(row_kind, market, symbol,
    account_ref)``; ``account_ref``/``venue`` with the intent's ``symbol`` form
    the per-row lock identity (design §5.1). Every value is a copy of the bound
    row only; the row stays the source.
    """

    plan_head_id: UUID
    plan_version: Annotated[StrictInt, Field(ge=1)]
    row_key: tuple[
        Literal["holding", "candidate"], Literal["kr"], _KrxSymbol, str | None
    ]
    account_ref: _PlanAccountRef
    venue: Literal["KRX"]
    session: _PlanText
    action: Literal["new", "add", "trim"]
    #: The entry row's invalidation price; ``None`` on a trim (target) intent.
    invalidation_price_krw: _PriceKrw | None = None


class ExecutionIntentV3(ExecutionIntentV1):
    """A v1-shaped kis_mock KRX intent bound to one published daily_plan row.

    Only the AT intent issuer (``plan_issuer``) builds one. ``LOCKED_ENVELOPE``
    and ``MAX_INTENT_NOTIONAL_KRW`` bound it exactly as they bound v1.
    """

    schema_version: Literal[3]  # type: ignore[assignment]
    plan: PlanBinding

    @model_validator(mode="after")
    def _plan_is_consistent(self) -> ExecutionIntentV3:
        plan = self.plan
        if plan.row_key[2] != self.symbol:
            raise ValueError("plan row symbol differs from the intent symbol")
        entry = plan.action in ("new", "add")
        if entry != (self.side == "buy"):
            raise ValueError("an entry intent buys and a trim intent sells")
        if entry != (plan.invalidation_price_krw is not None):
            raise ValueError("only an entry intent carries an invalidation price")
        if (
            plan.invalidation_price_krw is not None
            and plan.invalidation_price_krw >= self.limit_price_krw
        ):
            raise ValueError("invalidation price must be below the entry limit")
        return self


class LevelPlanBinding(_Contract):
    """hk 8004 (design 6939 §2d): the level-plan version a v3 intent was issued from.

    A level plan row is ``public.level_plans`` (hk 7464/8002). The binding names
    the scoring run that fed it, the batch that stored it, the plan row and its
    version, and the symbol-level lock identity. ``account_ref``/``venue`` with
    the intent's ``symbol`` form the same per-row lock identity the daily_plan
    binding uses, so both sources serialize on one lock (``row_lock``).

    A separate class from :class:`PlanBinding`: adding a field there would change
    the canonical digest of every stored daily_plan v3 intent.
    """

    scoring_run_id: UUID
    batch_id: Annotated[StrictInt, Field(ge=1)]
    plan_id: Annotated[StrictInt, Field(ge=1)]
    #: The per-(market, symbol) version of ``public.level_plans``.
    plan_version: Annotated[StrictInt, Field(ge=1)]
    market: Literal["kr"]
    #: The level plan row's side. ``reduce`` has no active shape until hk 8003,
    #: so the issuer refuses it; the field is stored so the binding is explicit.
    side: Literal["buy"]
    account_ref: _PlanAccountRef
    venue: Literal["KRX"]
    session: Literal["krx_regular"]
    invalidation_price_krw: _PriceKrw


class LevelPlanIntentV3(ExecutionIntentV1):
    """A v1-shaped kis_mock KRX intent bound to one level plan version.

    Same ``schema_version`` 3 and the same gateway path as the daily_plan-bound
    :class:`ExecutionIntentV3` (row lock, ``plan_version_stale``,
    ``prior_intent_unsettled``); only the binding differs. Only the level plan
    issuer builds one. ``LOCKED_ENVELOPE`` and ``MAX_INTENT_NOTIONAL_KRW`` bound
    it exactly as they bound v1.
    """

    schema_version: Literal[3]  # type: ignore[assignment]
    level_plan: LevelPlanBinding

    @model_validator(mode="after")
    def _binding_is_consistent(self) -> LevelPlanIntentV3:
        plan = self.level_plan
        if self.side != "buy":
            raise ValueError("a level plan buy binding issues a buy intent")
        if plan.invalidation_price_krw >= self.limit_price_krw:
            raise ValueError("invalidation price must be below the entry limit")
        return self


class LevelPlanReduceBinding(_Contract):
    """hk 8063: the level plan *reduce* version a v3 sell intent was issued from.

    A separate class from :class:`LevelPlanBinding`: a field added there would change
    the canonical digest of every stored buy intent. A reduce row has two price legs
    that cannot be sent together, so each leg is its own intent (``leg``), and the
    version is delivered one way only (``delivery``):

    * ``pre_submit``: the take-profit limit rests at the broker from the session open;
    * ``trigger``: Fillwire submits when the best bid reaches the target with depth.

    The stop leg is always a trigger (the best bid falls to the stop), whichever
    delivery the version uses; its ``delivery`` records the version's mode so a
    version can never be delivered both ways.
    """

    scoring_run_id: UUID
    batch_id: Annotated[StrictInt, Field(ge=1)]
    plan_id: Annotated[StrictInt, Field(ge=1)]
    plan_version: Annotated[StrictInt, Field(ge=1)]
    market: Literal["kr"]
    side: Literal["reduce"]
    leg: Literal["target", "stop"]
    delivery: Literal["pre_submit", "trigger"]
    account_ref: _PlanAccountRef
    venue: Literal["KRX"]
    session: Literal["krx_regular"]


class LevelPlanReduceIntentV3(ExecutionIntentV1):
    """A v1-shaped kis_mock KRX *sell* intent bound to one level plan reduce version.

    Same ``schema_version`` 3 and gateway path as the buy binding. ``limit_price_krw``
    is the leg's price floor (the take-profit target, or the stop leg's bounded floor)
    with no slippage allowance, so a child below it is refused by the gateway; the
    notional ceiling is the leg's highest price times the quantity, so a child above
    it is refused as well. The inventory range is exactly ``[held - quantity, held]``:
    the intent can never sell more than the position it was issued against.
    """

    schema_version: Literal[3]  # type: ignore[assignment]
    level_plan: LevelPlanReduceBinding

    @model_validator(mode="after")
    def _reduce_is_consistent(self) -> LevelPlanReduceIntentV3:
        inventory = self.inventory
        if self.side != "sell":
            raise ValueError("a level plan reduce binding issues a sell intent")
        if self.max_slippage_bps != 0:
            raise ValueError("a reduce intent allows no slippage below its floor")
        if self.max_notional_krw < self.max_quantity * self.limit_price_krw:
            raise ValueError("notional ceiling is below quantity times the floor")
        if inventory.max_position_after != inventory.position_at_authorization:
            raise ValueError("a sell cannot raise the position")
        if (
            inventory.position_at_authorization - self.max_quantity
            != inventory.min_position_after
        ):
            raise ValueError(
                "a reduce sells at most the quantity, never more than held"
            )
        return self


class LiveKisLevelPlanBinding(_Contract):
    """The exact KR or NXT level-plan version of a live KIS intent."""

    scoring_run_id: UUID
    batch_id: Annotated[StrictInt, Field(ge=1)]
    plan_id: Annotated[StrictInt, Field(ge=1)]
    plan_version: Annotated[StrictInt, Field(ge=1)]
    market: Literal["kr", "kr_nxt"]
    side: Literal["buy", "reduce"]
    account_ref: _PlanAccountRef
    venue: Literal["KRX", "NXT"]
    session: Literal["krx_regular", "nxt_pre", "nxt_after"]
    invalidation_price_krw: _PriceKrw | None = None
    leg: Literal["target", "stop"] | None = None
    delivery: Literal["pre_submit", "trigger"] | None = None

    @model_validator(mode="after")
    def _venue_and_session_match_market(self) -> LiveKisLevelPlanBinding:
        if (self.market, self.venue, self.session) not in {
            ("kr", "KRX", "krx_regular"),
            ("kr_nxt", "NXT", "nxt_pre"),
            ("kr_nxt", "NXT", "nxt_after"),
        }:
            raise ValueError("level plan market, venue and session disagree")
        return self


class LiveKisLevelPlanIntentV3(ExecutionIntentV1):
    """A live KIS v3 intent; existing mock v3 wire shapes stay unchanged."""

    schema_version: Literal[3]  # type: ignore[assignment]
    account: Literal["kis_live"]  # type: ignore[assignment]
    venue: Literal["krx", "nxt"]  # type: ignore[assignment]
    level_plan: LiveKisLevelPlanBinding

    @model_validator(mode="after")
    def _live_binding_and_caps_are_consistent(self) -> LiveKisLevelPlanIntentV3:
        from app.services.kis_live_p2_limits import (
            P2_ORDER_NOTIONAL_KRW,
            P2_PRICE_CAP,
            p2_order_quantity,
        )

        plan = self.level_plan
        if self.venue != plan.venue.lower():
            raise ValueError("intent venue differs from level plan venue")
        if (
            (P2_ORDER_NOTIONAL_KRW, P2_PRICE_CAP) != (1_000_000, 1_500_000)
            or self.limit_price_krw > P2_PRICE_CAP
            or self.max_quantity > p2_order_quantity(self.limit_price_krw)
        ):
            raise ValueError("intent exceeds the stage-one order limit")
        max_notional = 1_500_000 if self.max_quantity == 1 else 1_000_000
        if not (
            self.max_quantity * self.limit_price_krw
            <= self.max_notional_krw
            <= max_notional
        ):
            raise ValueError("intent notional is outside the stage-one limit")

        inventory = self.inventory
        if plan.side == "buy":
            if (
                self.side != "buy"
                or plan.invalidation_price_krw is None
                or plan.invalidation_price_krw >= self.limit_price_krw
                or plan.leg is not None
                or plan.delivery is not None
                or inventory.min_position_after != inventory.position_at_authorization
                or inventory.max_position_after
                != inventory.position_at_authorization + self.max_quantity
            ):
                raise ValueError("invalid live level-plan buy binding")
        elif (
            self.side != "sell"
            or plan.invalidation_price_krw is not None
            or plan.leg is None
            or plan.delivery is None
            or self.max_slippage_bps != 0
            or inventory.max_position_after != inventory.position_at_authorization
            or inventory.min_position_after
            != inventory.position_at_authorization - self.max_quantity
        ):
            raise ValueError("invalid live level-plan reduce binding")
        return self


class TossLiveLevelPlanBinding(_Contract):
    """hk 8354: the US regular-session level-plan version a live Toss intent binds.

    The same binding the KIS live path carries, for the US market: the plan row,
    its batch and scoring run, the plan version and the lock identity. ``venue``
    and ``session`` are the US regular session only (``US``/``us_regular``).
    ``invalidation_price_krw`` holds **whole USD cents** for this account: the
    column and field names are shared with the KR path, where the unit is whole
    KRW, and the intent's own ``limit_price_krw``/``max_notional_krw`` follow the
    same unit. A test pins the unit conversion in the issuer.
    """

    scoring_run_id: UUID
    batch_id: Annotated[StrictInt, Field(ge=1)]
    plan_id: Annotated[StrictInt, Field(ge=1)]
    plan_version: Annotated[StrictInt, Field(ge=1)]
    market: Literal["us"]
    side: Literal["buy"]
    account_ref: _PlanAccountRef
    venue: Literal["US"]
    session: Literal["us_regular"]
    invalidation_price_krw: _PriceKrw


class TossLiveLevelPlanIntentV3(ExecutionIntentV1):
    """A live Toss US regular-session buy intent bound to one level plan version.

    Same ``schema_version`` 3 and gateway path as the KIS live intent; the
    account and venue are the Toss US ones and the plan binding is US. Only the
    level plan issuer builds one.

    The money columns hold **whole USD cents** here, so the shared ceiling is read
    in that unit: ``max_notional_krw <= MAX_INTENT_NOTIONAL_KRW`` (5,000,000) is
    **USD 50,000** for a Toss intent, and the gateway's ``LOCKED_ENVELOPE`` check
    compares the same integer. The quantity is a whole number of shares, never a
    fraction. On top of that envelope this account carries the hk 8217 stage-one
    order bound (:data:`TOSS_LIVE_STAGE_ONE_NOTIONAL_CENTS`): one order can never
    authorize more than 1,500 USD, so ``max_quantity * limit_price_krw`` and the
    intent's own ceiling stay at or below it — that is floor(1,500 USD / limit)
    whole shares, and one share for a name at or below 1,500 USD.
    """

    schema_version: Literal[3]  # type: ignore[assignment]
    account: Literal["toss_live"]  # type: ignore[assignment]
    venue: Literal["us"]  # type: ignore[assignment]
    symbol: _UsSymbol  # type: ignore[assignment]
    level_plan: TossLiveLevelPlanBinding

    @model_validator(mode="after")
    def _toss_binding_is_consistent(self) -> TossLiveLevelPlanIntentV3:
        plan = self.level_plan
        inventory = self.inventory
        if self.side != "buy":
            raise ValueError("a Toss live level plan intent buys")
        if plan.invalidation_price_krw >= self.limit_price_krw:
            raise ValueError("invalidation price must be below the entry limit")
        if not (self.max_quantity * self.limit_price_krw <= self.max_notional_krw):
            raise ValueError("notional ceiling is below quantity times the limit")
        if (
            inventory.min_position_after != inventory.position_at_authorization
            or inventory.max_position_after
            != inventory.position_at_authorization + self.max_quantity
        ):
            raise ValueError("invalid Toss live level-plan buy binding")
        if (
            self.max_notional_krw > TOSS_LIVE_STAGE_ONE_NOTIONAL_CENTS
            or self.max_quantity * self.limit_price_krw
            > TOSS_LIVE_STAGE_ONE_NOTIONAL_CENTS
        ):
            raise ValueError("stage-one order bound exceeded")
        return self


class SubmitChild(_Contract):
    action: Literal["submit"]
    intent_id: UUID
    idempotency_key: IdempotencyKey
    quantity: _Quantity
    limit_price_krw: _PriceKrw


class AmendChild(_Contract):
    """Replaces a working order. Both values are required: a partial amend would
    leave the resulting exposure depending on what the broker holds.
    """

    action: Literal["amend"]
    intent_id: UUID
    idempotency_key: IdempotencyKey
    target_idempotency_key: IdempotencyKey
    quantity: _Quantity
    limit_price_krw: _PriceKrw


class CancelChild(_Contract):
    action: Literal["cancel"]
    intent_id: UUID
    idempotency_key: IdempotencyKey
    target_idempotency_key: IdempotencyKey


ChildRequest = Annotated[
    SubmitChild | AmendChild | CancelChild, Field(discriminator="action")
]

_CHILD_REQUEST_ADAPTER: Final[TypeAdapter[SubmitChild | AmendChild | CancelChild]] = (
    TypeAdapter(ChildRequest)
)


#: Upbit caps (design §3.2). A sell has no notional cap of its own (B7), so the
#: schema bound is only a sanity limit; a buy is bounded by its mandate.
MAX_UPBIT_QUANTITY: Final = Decimal("1000000")
MAX_UPBIT_LIMIT_PRICE_KRW: Final = 10_000_000_000
MIN_UPBIT_NOTIONAL_KRW: Final = 5_000
MAX_UPBIT_NOTIONAL_KRW: Final = 1_000_000_000_000
#: ``_place_order_impl`` refuses a client order id above 40 characters, and the
#: child key is the Upbit ``identifier``.
MAX_UPBIT_IDEMPOTENCY_KEY_LENGTH: Final = 40
_DECIMAL_PATTERN: Final = r"^[0-9]+(\.[0-9]{1,8})?$"


class PriceOffTick(ValueError):
    """The price is not a multiple of its Upbit KRW price unit."""


class PriceTickUnsupported(ValueError):
    """The price range uses a unit below 1 KRW, which a whole-KRW field cannot hold."""


def check_upbit_limit_price(price_krw: int) -> None:
    """Design §3.4. Raises :class:`PriceTickUnsupported` or :class:`PriceOffTick`."""
    price = Decimal(price_krw)
    if upbit_krw_tick(price) < 1:
        raise PriceTickUnsupported("price range uses a unit below 1 KRW")
    if not is_on_upbit_krw_tick(price):
        raise PriceOffTick("price is not on its Upbit KRW price unit")


def _positive_upbit_quantity(value: str) -> str:
    quantity = Decimal(value)
    if quantity <= 0 or quantity > MAX_UPBIT_QUANTITY:
        raise ValueError("quantity is outside the allowed range")
    return value


def _upbit_position(value: str) -> str:
    if Decimal(value) > MAX_UPBIT_QUANTITY * 1000:
        raise ValueError("position is outside the allowed range")
    return value


def _upbit_price_on_tick(value: int) -> int:
    check_upbit_limit_price(value)
    return value


_DecimalText = Annotated[str, StringConstraints(strict=True, pattern=_DECIMAL_PATTERN)]
UpbitQuantity = Annotated[_DecimalText, AfterValidator(_positive_upbit_quantity)]
_UpbitPosition = Annotated[_DecimalText, AfterValidator(_upbit_position)]
_UpbitPriceKrw = Annotated[StrictInt, Field(ge=1, le=MAX_UPBIT_LIMIT_PRICE_KRW)]
_UpbitSymbol = Annotated[
    str, StringConstraints(strict=True, pattern=r"^KRW-[A-Z0-9]{2,10}$")
]
_CodeSha = Annotated[str, StringConstraints(strict=True, pattern=r"^[0-9a-f]{40}$")]


class DecimalInventoryConstraint(_Contract):
    """The v2 form of :class:`InventoryConstraint`: exact decimal strings."""

    position_at_authorization: _UpbitPosition
    min_position_after: _UpbitPosition
    max_position_after: _UpbitPosition

    @model_validator(mode="after")
    def _range_is_ordered(self) -> DecimalInventoryConstraint:
        if Decimal(self.min_position_after) > Decimal(self.max_position_after):
            raise ValueError("min_position_after exceeds max_position_after")
        return self


class ExecutionIntentV2(_Contract):
    """An Upbit KRW intent. It exists only under a mandate (I1) and a sleeve.

    ``execution_mode`` has no default and never changes: a shadow intent can
    only ever reach the shadow forwarder (I6). ``origin='operator_exit'`` is the
    S6 operator exit and must name its exit row; every other intent comes from
    the strategy job.
    """

    schema_version: Literal[2]
    intent_id: UUID
    strategy: _Strategy
    account: Literal["upbit_live"]
    venue: Literal["upbit"]
    execution_mode: Literal["shadow", "live"]
    mandate_id: UUID
    sleeve_id: Annotated[StrictInt, Field(ge=1)]
    symbol: _UpbitSymbol
    side: Literal["buy", "sell"]
    max_quantity_decimal: UpbitQuantity
    max_notional_krw: Annotated[
        StrictInt, Field(ge=MIN_UPBIT_NOTIONAL_KRW, le=MAX_UPBIT_NOTIONAL_KRW)
    ]
    strategy_code_sha: _CodeSha
    limit_price_krw: Annotated[_UpbitPriceKrw, AfterValidator(_upbit_price_on_tick)]
    max_slippage_bps: Annotated[StrictInt, Field(ge=0, le=MAX_SLIPPAGE_BPS)]
    expires_at: AwareDatetime
    inventory: DecimalInventoryConstraint
    policy_version: _Reference
    model_version: _Reference | None = None
    authorization_ref: _Reference
    decision_ref: _Reference
    origin: Literal["strategy", "operator_exit"] = "strategy"
    operator_exit_id: UUID | None = None

    @model_validator(mode="after")
    def _origin_is_consistent(self) -> ExecutionIntentV2:
        if self.origin == "operator_exit":
            if self.operator_exit_id is None or self.side != "sell":
                raise ValueError("an operator exit is a sell that names its exit row")
            expected = f"operator-exit:{self.operator_exit_id}"
        else:
            if self.operator_exit_id is not None:
                raise ValueError("only an operator exit names an exit row")
            expected = f"mandate:{self.mandate_id}"
        if self.authorization_ref != expected:
            raise ValueError("authorization_ref does not name the authorization")
        return self


class UpbitLevelPlanBinding(_Contract):
    """The Upbit plan row and account fingerprint authorizing a v3 intent."""

    scoring_run_id: UUID
    batch_id: Annotated[StrictInt, Field(ge=1)]
    plan_id: Annotated[StrictInt, Field(ge=1)]
    plan_version: Annotated[StrictInt, Field(ge=1)]
    market: Literal["upbit"]
    side: Literal["buy", "reduce"]
    account_ref: Annotated[
        str, StringConstraints(strict=True, pattern=r"^upbit:upbit:[0-9a-f]{64}$")
    ]
    venue: Literal["UPBIT"]
    session: Literal["crypto_24h"]
    invalidation_price_krw: _UpbitPriceKrw | None = None
    leg: Literal["target", "stop"] | None = None
    delivery: Literal["pre_submit", "trigger"] | None = None


class UpbitLevelPlanIntentV3(_Contract):
    """A registry-authorized Upbit intent with exact decimal quantities."""

    schema_version: Literal[3]
    intent_id: UUID
    strategy: _Strategy
    account: Literal["upbit_live"]
    venue: Literal["upbit"]
    execution_mode: Literal["live"]
    symbol: _UpbitSymbol
    side: Literal["buy", "sell"]
    max_quantity_decimal: UpbitQuantity
    cap_remaining_quantity_decimal: UpbitQuantity | None = None
    max_notional_krw: Annotated[
        StrictInt, Field(ge=MIN_UPBIT_NOTIONAL_KRW, le=MAX_INTENT_NOTIONAL_KRW)
    ]
    limit_price_krw: Annotated[_UpbitPriceKrw, AfterValidator(_upbit_price_on_tick)]
    max_slippage_bps: Annotated[StrictInt, Field(ge=0, le=MAX_SLIPPAGE_BPS)]
    expires_at: AwareDatetime
    inventory: DecimalInventoryConstraint
    policy_version: _Reference
    model_version: _Reference | None = None
    authorization_ref: _Reference
    decision_ref: _Reference
    level_plan: UpbitLevelPlanBinding

    @model_validator(mode="after")
    def _binding_and_inventory_are_consistent(self) -> UpbitLevelPlanIntentV3:
        plan = self.level_plan
        quantity = Decimal(self.max_quantity_decimal)
        position = Decimal(self.inventory.position_at_authorization)
        minimum = Decimal(self.inventory.min_position_after)
        maximum = Decimal(self.inventory.max_position_after)
        if quantity * self.limit_price_krw > self.max_notional_krw:
            raise ValueError("notional ceiling is below quantity times limit")
        if plan.side == "buy":
            if (
                self.side != "buy"
                or self.cap_remaining_quantity_decimal is not None
                or plan.leg is not None
                or plan.delivery is not None
                or plan.invalidation_price_krw is None
                or plan.invalidation_price_krw >= self.limit_price_krw
                or minimum != position
                or maximum != position + quantity
            ):
                raise ValueError("buy intent and plan binding disagree")
        elif (
            self.side != "sell"
            or plan.leg is None
            or plan.delivery is None
            or plan.invalidation_price_krw is not None
            or self.max_slippage_bps != 0
            or minimum != position - quantity
            or maximum != position
        ):
            raise ValueError("reduce intent and plan binding disagree")
        return self


class UpbitSubmitChild(_Contract):
    """A submit against an ``upbit_live`` intent. ``quantity`` (integer) is not a
    field here, and ``quantity_decimal`` is not a field of :class:`SubmitChild`:
    the gateway refuses a child whose shape does not match its intent's account.
    """

    action: Literal["submit"]
    intent_id: UUID
    idempotency_key: IdempotencyKey
    quantity_decimal: UpbitQuantity
    limit_price_krw: _UpbitPriceKrw


_UPBIT_SUBMIT_ADAPTER: Final[TypeAdapter[UpbitSubmitChild]] = TypeAdapter(
    UpbitSubmitChild
)


# --- hk 8793: Binance spot demo (mock) level-plan intents --------------------

BINANCE_DEMO_ACCOUNT: Final = "binance_spot_demo"
BINANCE_DEMO_VENUE: Final = "binance"
#: The ``*_krw`` columns and the integer price fields hold **whole units of
#: 1e-8 USDT** for this account (the Toss account's cents are the precedent): a
#: USDT price has up to eight places, and a column that stores whole numbers must
#: not round it. ``0.662817 USDT`` is ``66_281_700``; ``41831.2 USDT`` is
#: ``4_183_120_000_000``. Quantities are exact decimal strings in the base asset.
BINANCE_USDT_SCALE: Final = 10**8
#: hk 8701's per-order notional cap (1,000 USDT) in the account's unit. A test
#: pins it to ``spot_demo.mcp_orders.MAX_ORDER_NOTIONAL_USDT``.
MAX_BINANCE_DEMO_NOTIONAL_E8: Final = 1_000 * BINANCE_USDT_SCALE
MAX_BINANCE_DEMO_PRICE_E8: Final = 10_000_000 * BINANCE_USDT_SCALE
MAX_BINANCE_DEMO_QUANTITY: Final = Decimal("1000000000")
_BINANCE_DECIMAL_PATTERN: Final = r"^[0-9]+(\.[0-9]{1,8})?$"


def _positive_binance_quantity(value: str) -> str:
    quantity = Decimal(value)
    if quantity <= 0 or quantity > MAX_BINANCE_DEMO_QUANTITY:
        raise ValueError("quantity is outside the allowed range")
    return value


BinanceDemoQuantity = Annotated[
    str,
    StringConstraints(strict=True, pattern=_BINANCE_DECIMAL_PATTERN),
    AfterValidator(_positive_binance_quantity),
]
_BinanceDemoPosition = Annotated[
    str, StringConstraints(strict=True, pattern=_BINANCE_DECIMAL_PATTERN)
]
_BinanceDemoPriceE8 = Annotated[StrictInt, Field(ge=1, le=MAX_BINANCE_DEMO_PRICE_E8)]
_BinanceDemoSymbol = Annotated[
    str, StringConstraints(strict=True, pattern=r"^[A-Z0-9]{2,16}USDT$")
]
_BinanceDemoAccountRef = Annotated[
    str,
    StringConstraints(strict=True, pattern=r"^binance_spot_demo:sha256:[0-9a-f]{64}$"),
]


class BinanceDemoInventory(_Contract):
    position_at_authorization: _BinanceDemoPosition
    min_position_after: _BinanceDemoPosition
    max_position_after: _BinanceDemoPosition

    @model_validator(mode="after")
    def _range_is_ordered(self) -> BinanceDemoInventory:
        if Decimal(self.min_position_after) > Decimal(self.max_position_after):
            raise ValueError("min_position_after exceeds max_position_after")
        return self


class BinanceDemoLevelPlanBinding(_Contract):
    """The ``binance`` level plan row a Spot Demo intent is issued from (hk 8793)."""

    scoring_run_id: UUID | None = None
    batch_id: Annotated[StrictInt, Field(ge=1)]
    plan_id: Annotated[StrictInt, Field(ge=1)]
    plan_version: Annotated[StrictInt, Field(ge=1)]
    market: Literal["binance"]
    side: Literal["buy", "reduce"]
    account_ref: _BinanceDemoAccountRef
    venue: Literal["BINANCE"]
    session: Literal["crypto_24h"]
    invalidation_price_e8: _BinanceDemoPriceE8 | None = None
    leg: Literal["target", "stop"] | None = None
    delivery: Literal["pre_submit", "trigger"] | None = None


class BinanceDemoLevelPlanIntentV3(_Contract):
    """A mock-only intent for the Binance Spot Demo account, bound to one plan row.

    Prices are whole units of 1e-8 USDT (:data:`BINANCE_USDT_SCALE`); the notional
    ceiling is in the same unit and never above hk 8701's 1,000 USDT per order.
    The account has no mandate, sleeve or live mode: it trades play money, and what
    authorizes an issue is the registry stage of its strategy (``mock_running``).
    """

    schema_version: Literal[3]
    intent_id: UUID
    strategy: _Strategy
    account: Literal["binance_spot_demo"]
    venue: Literal["binance"]
    symbol: _BinanceDemoSymbol
    side: Literal["buy", "sell"]
    max_quantity_decimal: BinanceDemoQuantity
    max_notional_usdt_e8: Annotated[
        StrictInt, Field(ge=1, le=MAX_BINANCE_DEMO_NOTIONAL_E8)
    ]
    limit_price_usdt_e8: _BinanceDemoPriceE8
    max_slippage_bps: Annotated[StrictInt, Field(ge=0, le=MAX_SLIPPAGE_BPS)]
    expires_at: AwareDatetime
    inventory: BinanceDemoInventory
    policy_version: _Reference
    model_version: _Reference | None = None
    authorization_ref: _Reference
    decision_ref: _Reference
    level_plan: BinanceDemoLevelPlanBinding

    @model_validator(mode="after")
    def _binding_and_inventory_are_consistent(self) -> BinanceDemoLevelPlanIntentV3:
        plan = self.level_plan
        quantity = Decimal(self.max_quantity_decimal)
        position = Decimal(self.inventory.position_at_authorization)
        minimum = Decimal(self.inventory.min_position_after)
        maximum = Decimal(self.inventory.max_position_after)
        if quantity * self.limit_price_usdt_e8 > self.max_notional_usdt_e8:
            raise ValueError("notional ceiling is below quantity times limit")
        if plan.side == "buy":
            if (
                self.side != "buy"
                or plan.leg is not None
                or plan.delivery is not None
                or plan.invalidation_price_e8 is None
                or plan.invalidation_price_e8 >= self.limit_price_usdt_e8
                or minimum != position
                or maximum != position + quantity
            ):
                raise ValueError("buy intent and plan binding disagree")
        elif (
            self.side != "sell"
            or plan.leg is None
            or plan.delivery is None
            or plan.invalidation_price_e8 is not None
            or self.max_slippage_bps != 0
            or minimum != position - quantity
            or maximum != position
        ):
            raise ValueError("reduce intent and plan binding disagree")
        return self


def usdt_to_e8(value: str | Decimal) -> int:
    """A USDT decimal as whole units of 1e-8 USDT; refuses a value with more places."""
    exact = Decimal(value) * BINANCE_USDT_SCALE
    if exact != exact.to_integral_value():
        raise ValueError("a USDT price has at most eight decimal places")
    return int(exact)


def e8_to_usdt(value: int) -> str:
    """The exact decimal text of whole units of 1e-8 USDT (no exponent)."""
    return format(Decimal(value) / BINANCE_USDT_SCALE, "f")


def _usdt_text_in_range(value: str) -> str:
    if not 1 <= usdt_to_e8(value) <= MAX_BINANCE_DEMO_PRICE_E8:
        raise ValueError("price is outside the allowed range")
    return value


BinanceDemoUsdt = Annotated[
    str,
    StringConstraints(strict=True, pattern=_BINANCE_DECIMAL_PATTERN),
    AfterValidator(_usdt_text_in_range),
]


class BinanceDemoSubmitChild(_Contract):
    """A submit against a ``binance_spot_demo`` intent (hk 8793).

    Wire shape agreed with fillwire (hk 8794): ``quantity_decimal`` and
    ``limit_price_usdt`` are exact decimal strings (the base asset and USDT). The
    ``limit_price_usdt`` field is what tells this shape from the Upbit one.
    """

    action: Literal["submit"]
    intent_id: UUID
    idempotency_key: Annotated[
        str,
        StringConstraints(
            strict=True,
            min_length=8,
            max_length=40,
            pattern=r"^[A-Za-z0-9][A-Za-z0-9._:-]*$",
        ),
    ]
    quantity_decimal: BinanceDemoQuantity
    limit_price_usdt: BinanceDemoUsdt

    @property
    def limit_price_e8(self) -> int:
        return usdt_to_e8(self.limit_price_usdt)


KIS_US_DAY_ACCOUNT: Final = "kis_live_us_day"
_UsdCents = Annotated[StrictInt, Field(ge=1, le=1_000_000_000)]
_USSymbol = Annotated[
    str,
    StringConstraints(strict=True, pattern=r"^[A-Z][A-Z0-9]{0,9}(\.[A-Z0-9]{1,4})?$"),
]


class AlpacaPaperLevelPlanBinding(_Contract):
    """US plan identity for an Alpaca paper order."""

    scoring_run_id: UUID
    batch_id: Annotated[StrictInt, Field(ge=1)]
    plan_id: Annotated[StrictInt, Field(ge=1)]
    plan_version: Annotated[StrictInt, Field(ge=1)]
    market: Literal["us"]
    side: Literal["buy", "reduce"]
    account_ref: _PlanAccountRef
    venue: Literal["US"]
    session: Literal["us_pre", "us_regular", "us_post"]
    invalidation_price_krw: _PriceKrw | None = None
    leg: Literal["target", "stop"] | None = None
    delivery: Literal["pre_submit", "trigger"] | None = None


class AlpacaPaperLevelPlanIntentV3(ExecutionIntentV1):
    """A whole-share paper limit authorization, with prices in USD cents."""

    schema_version: Literal[3]  # type: ignore[assignment]
    account: Literal["alpaca_paper"]  # type: ignore[assignment]
    venue: Literal["us"]  # type: ignore[assignment]
    symbol: _USSymbol  # type: ignore[assignment]
    level_plan: AlpacaPaperLevelPlanBinding

    @model_validator(mode="after")
    def _paper_binding_is_consistent(self) -> AlpacaPaperLevelPlanIntentV3:
        plan = self.level_plan
        inventory = self.inventory
        if self.max_quantity * self.limit_price_krw > self.max_notional_krw:
            raise ValueError("notional ceiling is below quantity times the limit")
        held = inventory.position_at_authorization
        if plan.side == "buy":
            if (
                self.side != "buy"
                or plan.invalidation_price_krw is None
                or plan.invalidation_price_krw >= self.limit_price_krw
                or plan.leg is not None
                or plan.delivery is not None
                or inventory.min_position_after != held
                or inventory.max_position_after != held + self.max_quantity
            ):
                raise ValueError("invalid Alpaca paper buy binding")
        elif (
            self.side != "sell"
            or plan.invalidation_price_krw is not None
            or plan.leg is None
            or plan.delivery is None
            or self.max_slippage_bps != 0
            or inventory.min_position_after != held - self.max_quantity
            or inventory.max_position_after != held
        ):
            raise ValueError("invalid Alpaca paper reduce binding")
        return self


class KisUsDayMandate(_Contract):
    mandate_id: UUID
    account: Literal["kis_live_us_day"]
    execution_mode: Literal["shadow"]
    strategy: _Strategy
    sleeve_id: Annotated[StrictInt, Field(ge=1)]
    allowed_symbols: Annotated[
        tuple[_USSymbol, ...], Field(min_length=1, max_length=32)
    ]
    budget_usd_cents: _UsdCents
    price_band_bps: Annotated[StrictInt, Field(ge=0, le=MAX_SLIPPAGE_BPS)]
    expires_at: AwareDatetime


class ExecutionIntentV4(_Contract):
    schema_version: Literal[4]
    intent_id: UUID
    account: Literal["kis_live_us_day"]
    venue: Literal["kis_us_day"]
    execution_mode: Literal["shadow"]
    mandate_id: UUID
    sleeve_id: Annotated[StrictInt, Field(ge=1)]
    strategy: _Strategy
    symbol: _USSymbol
    side: Literal["buy", "sell"]
    max_quantity: _Quantity
    max_notional_usd_cents: _UsdCents
    limit_price_usd_cents: _UsdCents
    expires_at: AwareDatetime
    decision_ref: _Reference


class KisUsDaySubmitChild(_Contract):
    action: Literal["submit"]
    intent_id: UUID
    idempotency_key: IdempotencyKey
    quantity: _Quantity
    limit_price_usd_cents: _UsdCents


AnyChild = (
    SubmitChild
    | AmendChild
    | CancelChild
    | UpbitSubmitChild
    | KisUsDaySubmitChild
    | BinanceDemoSubmitChild
)


def _is_upbit_submit(payload: object) -> bool:
    return (
        isinstance(payload, dict)
        and payload.get("action") == "submit"
        and "quantity_decimal" in payload
    )


def parse_child_request(payload: object) -> AnyChild:
    """Validate one child request at the transport boundary.

    USD-cent requests use the v4 shadow shape. A submit that carries
    ``quantity_decimal`` uses the Upbit shape.
    Every other payload takes the v1 path it always took, so a kis_mock request
    is validated, refused and digested exactly as before.
    """
    if isinstance(payload, dict) and "limit_price_usd_cents" in payload:
        return KisUsDaySubmitChild.model_validate(payload)
    if isinstance(payload, dict) and "limit_price_usdt" in payload:
        return BinanceDemoSubmitChild.model_validate(payload)
    if _is_upbit_submit(payload):
        return _UPBIT_SUBMIT_ADAPTER.validate_python(payload)
    return _CHILD_REQUEST_ADAPTER.validate_python(payload)


class ChildIdentity(BaseModel):
    """The fields every child has, whatever its account (design 5438 §3.3)."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    action: Literal["submit", "amend", "cancel"]
    intent_id: UUID
    idempotency_key: IdempotencyKey


def misshaped_submit_identity(payload: object) -> ChildIdentity | None:
    """Who a rejected submit was for, when only its field set can be at fault.

    A submit that carries the integer ``quantity``, or no ``quantity_decimal``,
    is read as the kis_mock shape and judged by that shape's limits, so a
    request meant for an ``upbit_live`` intent can fail validation before
    anybody knew which account it was for. This returns its identity so the
    gateway can look the intent up and answer the account-shape refusal the
    contract promises. Any other rejected payload returns ``None``.
    """
    if not isinstance(payload, dict) or payload.get("action") != "submit":
        return None
    if "quantity" not in payload and "quantity_decimal" in payload:
        return None
    try:
        return ChildIdentity.model_validate(payload)
    except ValidationError:
        return None


def child_quantity(child: Any) -> Decimal | None:
    """The quantity a child asks for, exact, whichever shape it has."""
    if isinstance(child, (UpbitSubmitChild, BinanceDemoSubmitChild)):
        return Decimal(child.quantity_decimal)
    quantity = getattr(child, "quantity", None)
    return None if quantity is None else Decimal(quantity)


def contract_digest(contract: BaseModel) -> str:
    """SHA-256 of the canonical JSON form; equal payloads have equal digests."""
    canonical = json.dumps(
        contract.model_dump(mode="json"), sort_keys=True, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
