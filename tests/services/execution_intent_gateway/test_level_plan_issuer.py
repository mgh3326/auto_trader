"""hk 8004 — the level plan issuer: one plan version → one E1 v3 intent.

Pure and fake-backed; the SQL readers and the table CHECKs run in CI
(``test_level_plan_intent_db.py``). The gateway-level proofs (one send for a
duplicate or reconnect trigger, a superseded version sending nothing) are in
``test_level_plan_trigger.py``.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest

from app.schemas.execution_intent import (
    ExecutionIntentV3,
    LevelPlanIntentV3,
    contract_digest,
)
from app.services.execution_intent_gateway.decisions import ChildSnapshot, ChildState
from app.services.execution_intent_gateway.level_plan_issuer import (
    OTHER_BINDING,
    REFUSAL_CODES,
    IssueRequest,
    LevelPlanRefused,
    PriorStatus,
    assess_prior,
    build_level_plan_intent,
    cancel_blocker,
    cancel_key,
    check_row,
    issue_level_plan_intent,
    krx_session_close,
    level_plan_intent_id,
    submit_key,
    trigger_child,
)
from app.services.execution_intent_gateway.plan_binding import snapshot_of_level_plan
from app.services.execution_intent_gateway.query import (
    LedgerEvidence,
    LedgerOrder,
    Reconciliation,
    Unresolved,
    UnresolvedReason,
    WorkingOrder,
)
from app.services.execution_intent_gateway.store import (
    MAX_INTENT_LIFETIME,
    IntentConflict,
)
from tests.services.execution_intent_gateway.level_plan_support import (
    ACCOUNT,
    DAY,
    DAY_TEXT,
    NOW,
    SCORING_RUN,
    SYMBOL,
    FakeCash,
    FakeEvidence,
    FakeSource,
    LevelTable,
    MemoryRecorder,
    MemoryWriter,
    fake_close,
    make_funding,
    plan_row,
)
from tests.services.execution_intent_gateway.reduce_support import REDUCE_REFUSALS
from tests.services.execution_intent_gateway.support import (
    MemoryGatewayStore,
    intent_snapshot,
)
from tests.services.execution_intent_gateway.test_level_plan_live_issuance import (
    LIVE_REFUSALS,
)

pytestmark = pytest.mark.unit

CLOSE = datetime(2026, 12, 2, 6, 30, tzinfo=UTC)
SENT_AT = NOW


class Harness:
    """One issuer run: a plan table, a journal, a ledger and spies."""

    def __init__(self, *rows: Any) -> None:
        self.events: list[str] = []
        self.table = LevelTable(*(rows or (plan_row(),)))
        self.store = MemoryGatewayStore(events=self.events)
        self.source = FakeSource(self.table, self.store, events=self.events)
        self.evidence = FakeEvidence(events=self.events)
        self.writer = MemoryWriter(self.store, events=self.events)
        self.cancelled: list[str] = []
        self.cash = FakeCash()
        self.recorder = MemoryRecorder()
        self.funding = make_funding(self.cash, recorder=self.recorder)

    async def cancel(self, child: Any) -> Any:
        self.events.append(f"cancel:{child.idempotency_key}")
        self.cancelled.append(child.idempotency_key)
        return SimpleNamespace(status="accepted", reason=None)

    async def issue(
        self,
        plan_id: int = 90001,
        *,
        now: datetime = NOW,
        position: int = 0,
        account_ref: str | None = ACCOUNT,
        cancel: bool = True,
        close: Any = fake_close,
    ) -> Any:
        self.cash.read_at = now  # the broker answers at the scenario's clock
        return await issue_level_plan_intent(
            self.source,
            self.evidence,
            self.writer,
            request=IssueRequest(
                plan_id=plan_id, position=position, account_ref=account_ref
            ),
            now=now,
            funding=self.funding,
            cancel=self.cancel if cancel else None,
            session_close=close,
        )

    def sent(self, intent_id: UUID, key: str, order_no: str, **kwargs: Any) -> None:
        """A prior intent that sent one order the broker accepted."""
        child = ChildSnapshot(
            child_id=len(self.store.children) + 1,
            idempotency_key=key,
            request_digest=f"digest-{key}",
            action="submit",
            target_idempotency_key=None,
            quantity=kwargs.get("quantity", 100),
            limit_price_krw=10_000,
            state=kwargs.get("state", ChildState.ACCEPTED),
            refusal_reason=None,
            broker_order_id=order_no if kwargs.get("numbered", True) else None,
            result=None,
            created_at=SENT_AT,
        )
        self.store.children.append(child)
        self.store._intent_of_child[child.child_id] = intent_id


async def _prior_intent(harness: Harness, *, plan_id: int, version: int) -> UUID:
    """A stored level plan intent for an earlier plan version of the symbol."""
    row = harness.table.add(plan_id=plan_id, plan_version=version)
    intent = build_level_plan_intent(
        row=row,
        parsed=check_row(row, now=NOW),
        account_ref=ACCOUNT,
        position=0,
        prior_filled_quantity=0,
        issue_day=DAY,
        session_close=CLOSE,
    )
    await harness.writer.store_intent(intent, now=NOW)
    return intent.intent_id


# --- the binding is stored -----------------------------------------------------


@pytest.mark.asyncio
async def test_the_scoring_run_batch_plan_version_symbol_and_side_are_bound() -> None:
    harness = Harness(plan_row())
    result = await harness.issue()

    assert result.created is True
    intent = result.intent
    assert isinstance(intent, LevelPlanIntentV3)
    binding = intent.level_plan
    assert binding.scoring_run_id == SCORING_RUN
    assert binding.batch_id == 4101
    assert binding.plan_id == 90001
    assert binding.plan_version == 3
    assert binding.side == "buy" and intent.side == "buy"
    assert intent.symbol == SYMBOL
    assert (binding.market, binding.venue, binding.session) == (
        "kr",
        "KRX",
        "krx_regular",
    )
    assert binding.account_ref == ACCOUNT
    assert binding.invalidation_price_krw == 9_400
    # What the gateway reads back: the same binding, in the v3 lock identity.
    snapshot = result.snapshot
    assert snapshot == snapshot_of_level_plan(intent)
    assert snapshot.schema_version == 3
    assert (snapshot.level_plan_id, snapshot.level_plan_batch_id) == (90001, 4101)
    assert snapshot.scoring_run_id == SCORING_RUN
    assert snapshot.plan_version == 3 and snapshot.level_plan_side == "buy"
    assert (snapshot.plan_account_ref, snapshot.plan_venue) == (ACCOUNT, "KRX")
    assert snapshot.plan_head_id is None and snapshot.plan_row_key is None
    assert harness.writer.stored == [intent]


@pytest.mark.asyncio
async def test_the_intent_is_exactly_the_plan_row_and_inside_the_envelope() -> None:
    harness = Harness(plan_row())
    intent = (await harness.issue()).intent
    assert intent is not None
    assert intent.max_quantity == 150
    assert intent.limit_price_krw == 10_000
    assert intent.max_notional_krw == 1_500_000
    # (10200 - 10000) / 10000 = 200 bp, below the 500 bp envelope cap.
    assert intent.max_slippage_bps == 200
    assert intent.account == "kis_mock" and intent.venue == "krx"
    assert intent.inventory.position_at_authorization == 0
    assert intent.inventory.max_position_after == 150
    assert intent.authorization_ref == f"level-plan:{SCORING_RUN}:4101:90001"
    assert intent.policy_version == "level-plan-v1"


def test_a_wide_zone_is_capped_at_the_envelope_slippage() -> None:
    row = plan_row(price_upper=Decimal("11000"))
    intent = build_level_plan_intent(
        row=row,
        parsed=check_row(row, now=NOW),
        account_ref=ACCOUNT,
        position=0,
        prior_filled_quantity=0,
        issue_day=DAY,
        session_close=CLOSE,
    )
    assert intent.max_slippage_bps == 500


def test_a_level_plan_intent_is_not_a_daily_plan_intent() -> None:
    assert not issubclass(LevelPlanIntentV3, ExecutionIntentV3)
    assert "plan" not in LevelPlanIntentV3.model_fields
    assert "level_plan" not in ExecutionIntentV3.model_fields


def test_the_daily_plan_v3_digest_is_unchanged() -> None:
    """Existing stored v3 intents keep their digest: ``PlanBinding`` is untouched.

    The constant was computed from ``app/schemas/execution_intent.py`` at the
    commit before hk 8004, and equals today's output for the same payload.
    """
    intent = ExecutionIntentV3.model_validate(
        {
            "schema_version": 3,
            "intent_id": UUID("00000000-0000-4000-8000-000000000001"),
            "strategy": "plan-entry-test",
            "account": "kis_mock",
            "venue": "krx",
            "symbol": "005930",
            "side": "buy",
            "max_quantity": 10,
            "max_notional_krw": 700_000,
            "limit_price_krw": 70_000,
            "max_slippage_bps": 71,
            "expires_at": datetime(2026, 11, 2, 7, 0, tzinfo=UTC),
            "inventory": {
                "position_at_authorization": 0,
                "min_position_after": 0,
                "max_position_after": 10,
            },
            "policy_version": "policy-v1",
            "authorization_ref": "daily-plan:x:1",
            "plan": {
                "plan_head_id": UUID("00000000-0000-4000-8000-0000000000aa"),
                "plan_version": 1,
                "row_key": ("candidate", "kr", "005930", None),
                "account_ref": ACCOUNT,
                "venue": "KRX",
                "session": "regular",
                "action": "new",
                "invalidation_price_krw": 65_000,
            },
        }
    )
    assert contract_digest(intent) == (
        "227f65fffb4bf41051923eed2bb6be109ed5a0dcc6ff27a745b2492b46b5d908"
    )


# --- one refusal per closed code -----------------------------------------------


def _row(**overrides: Any) -> Any:
    return plan_row(**overrides)


#: (name, plan row overrides, expected code). One case per row-level code.
ROW_CASES: list[tuple[str, dict[str, Any], str]] = [
    ("watch", {"state": "watch", "reason_code": "zone_empty"}, "row_not_active"),
    ("v2_group_null", {"session": None, "venue": None}, "row_not_v2"),
    ("v2_trigger_null", {"trigger_kind": None}, "row_not_v2"),
    ("no_scoring_run", {"scoring_run_id": None}, "scoring_run_missing"),
    (
        "live_account",
        {"account_type": "live", "mock_only": False},
        "account_type_not_mock",
    ),
    ("demo_account", {"account_type": "demo"}, "account_type_not_mock"),
    ("not_mock_only", {"mock_only": False}, "account_type_not_mock"),
    ("nxt_market", {"market": "kr_nxt"}, "market_not_supported"),
    ("nxt_venue", {"venue": "NXT"}, "venue_not_supported"),
    ("nxt_session", {"session": "nxt_pre"}, "session_not_supported"),
    ("unknown_side", {"side": "hold"}, "side_not_supported"),
    # A ``reduce`` row takes the reduce path (hk 8063); this one carries the buy
    # trigger, which is not the reduce rule.
    ("reduce_with_the_buy_trigger", {"side": "reduce"}, "trigger_not_supported"),
    ("long_horizon", {"horizon": "long"}, "horizon_not_supported"),
    ("above_trigger", {"trigger_kind": "price_at_or_above"}, "trigger_not_supported"),
    ("price_method", {"price_method": "market"}, "price_method_not_supported"),
    (
        "reduce_trigger",
        {"trigger_kind": "bid_target_or_stop"},
        "trigger_not_supported",
    ),
    (
        "legacy_trigger_never_starts_an_order",
        {"trigger_kind": "price_at_or_below", "price_method": "limit_zone"},
        "trigger_not_supported",
    ),
    (
        "ask_trigger_with_the_old_method",
        {"price_method": "limit_zone"},
        "price_method_not_supported",
    ),
    ("short_symbol", {"symbol": "12345"}, "symbol_invalid"),
    ("lower_symbol", {"symbol": "12345a"}, "symbol_invalid"),
    ("fractional_limit", {"price_lower": Decimal("10000.5")}, "price_not_whole_krw"),
    ("zero_limit", {"price_lower": Decimal("0")}, "price_not_whole_krw"),
    ("fractional_ceiling", {"price_upper": Decimal("10200.5")}, "price_not_whole_krw"),
    ("no_invalidation", {"invalidation_price": None}, "price_not_whole_krw"),
    ("inverted_zone", {"price_upper": Decimal("9900")}, "price_zone_invalid"),
    (
        "invalidation_at_limit",
        {"invalidation_price": Decimal("10000")},
        "invalidation_not_below_limit",
    ),
    (
        "invalidation_above",
        {"invalidation_price": Decimal("10100")},
        "invalidation_not_below_limit",
    ),
    ("fractional_qty", {"quantity": Decimal("150.5")}, "quantity_not_whole"),
    ("zero_qty", {"quantity": Decimal("0")}, "quantity_not_whole"),
    ("no_qty", {"quantity": None}, "quantity_not_whole"),
    ("over_cap", {"quantity": Decimal("501")}, "notional_cap_exceeded"),
    ("expired", {"valid_until": NOW - timedelta(seconds=1)}, "row_expired"),
    ("expires_now", {"valid_until": NOW}, "row_expired"),
    ("no_expiry", {"valid_until": None}, "row_expired"),
    ("naive_expiry", {"valid_until": datetime(2026, 12, 8, 12, 0)}, "row_expired"),
    ("bad_rule_version", {"rule_version": "level plan v1"}, "intent_invalid"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "overrides", "code"),
    ROW_CASES,
    ids=lambda v: v if isinstance(v, str) else None,
)
async def test_a_row_that_is_not_issuable_is_refused_and_stores_nothing(
    name: str, overrides: dict[str, Any], code: str
) -> None:
    harness = Harness(_row(**overrides))
    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue()
    assert refused.value.code == code
    assert harness.writer.stored == []
    assert harness.cancelled == []
    assert harness.evidence.reads == []


@pytest.mark.asyncio
async def test_an_unknown_plan_is_refused() -> None:
    harness = Harness(plan_row())
    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue(plan_id=424242)
    assert refused.value.code == "plan_not_found"


@pytest.mark.asyncio
@pytest.mark.parametrize("account_ref", [None, "", "acct_xyz", "ACCT_" + "a" * 32])
async def test_an_account_that_cannot_be_derived_is_refused_never_invented(
    account_ref: str | None,
) -> None:
    harness = Harness(plan_row())
    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue(account_ref=account_ref)
    assert refused.value.code == "account_unassigned"
    assert harness.writer.stored == []


@pytest.mark.asyncio
async def test_a_negative_position_is_refused_before_anything_is_read() -> None:
    harness = Harness(plan_row())
    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue(position=-1)
    assert refused.value.code == "position_invalid"
    assert harness.events == []


@pytest.mark.asyncio
async def test_a_closed_or_unknown_calendar_issues_nothing() -> None:
    harness = Harness(plan_row())

    def unknown(day: Any) -> tuple[str, None]:
        return "unknown", None

    def holiday(day: Any) -> tuple[str, None]:
        return "closed", None

    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue(close=unknown)
    assert refused.value.code == "calendar_unknown"
    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue(close=holiday)
    assert refused.value.code == "session_closed"
    # After the close of the issue day.
    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue(now=CLOSE)
    assert refused.value.code == "session_closed"
    assert harness.writer.stored == []


def test_the_real_calendar_closes_a_saturday_and_opens_a_wednesday() -> None:
    status, close = krx_session_close(DAY)
    assert (status, close) == ("open", CLOSE)
    assert krx_session_close(DAY + timedelta(days=3)) == ("closed", None)


def test_prior_fills_cannot_be_negative_or_exhaust_the_plan() -> None:
    row = plan_row()
    parsed = check_row(row, now=NOW)
    kwargs: dict[str, Any] = {
        "row": row,
        "parsed": parsed,
        "account_ref": ACCOUNT,
        "position": 0,
        "issue_day": DAY,
        "session_close": CLOSE,
    }
    with pytest.raises(LevelPlanRefused) as refused:
        build_level_plan_intent(prior_filled_quantity=-1, **kwargs)
    assert refused.value.code == "prior_fills_invalid"
    for filled in (150, 151):
        with pytest.raises(LevelPlanRefused) as refused:
            build_level_plan_intent(prior_filled_quantity=filled, **kwargs)
        assert refused.value.code == "no_remaining_quantity"


@pytest.mark.asyncio
async def test_the_store_refusing_a_different_intent_under_the_id_is_a_conflict() -> (
    None
):
    harness = Harness(plan_row())

    async def conflict(intent: Any, *, now: Any) -> None:
        raise IntentConflict("intent id is stored with different contents")

    harness.writer.store_intent = conflict  # type: ignore[method-assign]
    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue()
    assert refused.value.code == "intent_conflict"


@pytest.mark.asyncio
async def test_an_existing_intent_of_another_version_under_the_id_is_a_conflict() -> (
    None
):
    harness = Harness(plan_row())
    intent_id = level_plan_intent_id("kr", SYMBOL, 3, DAY)
    harness.store.intents[intent_id] = replace(
        intent_snapshot(intent_id=intent_id, symbol=SYMBOL),
        schema_version=3,
        level_plan_id=90001,
        plan_version=2,
    )
    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue()
    assert refused.value.code == "intent_conflict"


def test_the_refusal_vocabulary_is_closed_and_every_code_is_exercised() -> None:
    seen = {code for _, _, code in ROW_CASES} | {
        "plan_not_found",
        "account_unassigned",
        "position_invalid",
        "calendar_unknown",
        "session_closed",
        "plan_version_stale",
        "prior_order_status_unknown",
        "prior_order_working",
        "prior_intent_unsettled",
        "prior_fills_invalid",
        "no_remaining_quantity",
        "intent_conflict",
        # hk 8027: exercised in test_level_plan_funding.py
        "not_funded",
        "cash_unknown",
        "account_busy",
        # hk 8063: exercised in test_level_plan_reduce.py
        *REDUCE_REFUSALS,
        # hk 8426: exercised in test_level_plan_http_route.py
        "position_unproven",
        "protected_exceeds_position",
        # hk 8274: exercised in test_level_plan_live_issuance.py
        *LIVE_REFUSALS,
        # hk 8354: exercised in test_level_plan_toss_issuance.py
        "price_not_whole_cent",
        "toss_live_us_disabled",
        # hk 8500: exercised through the Upbit level-plan issue route.
        "upbit_live_disabled",
        "delivery_mode_unsupported",
        "quote_unavailable",
        "quote_stale",
        # hk 8217/8354: a Toss order beyond the per-order stage-one bound
        "stage_one_cap_exceeded",
    }
    assert seen == REFUSAL_CODES
    with pytest.raises(ValueError):
        LevelPlanRefused("made_up_code")


# --- a superseded version issues nothing ----------------------------------------


@pytest.mark.asyncio
async def test_a_superseded_version_stores_nothing_and_reads_no_order() -> None:
    harness = Harness(plan_row(plan_id=90001, plan_version=3))
    harness.table.add(plan_id=90002)  # version 4, an active plan of the same symbol
    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue(plan_id=90001)
    assert refused.value.code == "plan_version_stale"
    assert refused.value.detail == {"plan_version": 3, "latest_version": 4}
    assert harness.writer.stored == []
    assert harness.cancelled == []
    assert harness.evidence.reads == []


@pytest.mark.asyncio
async def test_a_newer_watch_version_supersedes_too() -> None:
    harness = Harness(plan_row(plan_id=90001, plan_version=3))
    harness.table.add(plan_id=90002, state="watch", reason_code="stale_bars")
    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue(plan_id=90001)
    assert refused.value.code == "plan_version_stale"
    # The newest version is the only one that may trade, and it is a watch row.
    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue(plan_id=90002)
    assert refused.value.code == "row_not_active"


@pytest.mark.asyncio
async def test_another_symbols_newer_version_does_not_supersede() -> None:
    harness = Harness(plan_row(plan_id=90001, plan_version=3))
    harness.table.add(plan_id=90002, symbol="654321")
    assert (await harness.issue(plan_id=90001)).created is True


@pytest.mark.asyncio
async def test_the_newest_version_is_issued() -> None:
    harness = Harness(plan_row(plan_id=90001, plan_version=3))
    harness.table.add(plan_id=90002)
    result = await harness.issue(plan_id=90002)
    assert result.intent is not None
    assert result.intent.level_plan.plan_id == 90002
    assert result.intent.level_plan.plan_version == 4


# --- determinism ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_same_plan_on_the_same_day_is_the_same_intent_whatever_the_clock() -> (
    None
):
    first = Harness(plan_row())
    second = Harness(plan_row())
    a = (await first.issue(now=NOW)).intent
    b = (await second.issue(now=NOW + timedelta(hours=3, seconds=17))).intent
    assert a is not None and b is not None
    assert a.intent_id == b.intent_id
    assert a.model_dump(mode="json") == b.model_dump(mode="json")
    assert contract_digest(a) == contract_digest(b)


@pytest.mark.asyncio
async def test_another_day_or_another_version_is_another_intent() -> None:
    base = level_plan_intent_id("kr", SYMBOL, 3, DAY)
    assert base != level_plan_intent_id("kr", SYMBOL, 3, DAY + timedelta(days=1))
    assert base != level_plan_intent_id("kr", SYMBOL, 4, DAY)
    assert base != level_plan_intent_id("kr", "654321", 3, DAY)
    assert base == level_plan_intent_id("kr", SYMBOL, 3, DAY)


def test_a_row_the_producer_stores_for_a_buy_is_issuable() -> None:
    """The producer's own buy mapping (``v2.derive_buy``) is what the issuer reads."""
    from app.services.level_plans import v2

    fields = v2.derive_buy(
        market="kr",
        state="active",
        buy_limit_price=Decimal("10000"),
        buy_max_price=Decimal("10200"),
        quantity=Decimal("150"),
        mock_only=True,
        cutoff_at=NOW - timedelta(minutes=8),
    )
    row = plan_row(
        trigger_kind=fields.trigger_kind,
        trigger_params=fields.trigger_params,
        price_method=fields.price_method,
        side=fields.side,
        horizon=fields.horizon,
        session=fields.session,
        venue=fields.venue,
        account_type=fields.account_type,
        rule_version=fields.rule_version,
        price_lower=fields.price_lower,
        price_upper=fields.price_upper,
    )
    parsed = check_row(row, now=NOW)
    intent = build_level_plan_intent(
        row=row,
        parsed=parsed,
        account_ref=ACCOUNT,
        position=0,
        prior_filled_quantity=0,
        issue_day=DAY,
        session_close=CLOSE,
    )
    assert intent.limit_price_krw == 10_000 and intent.max_quantity == 150


def test_a_held_symbols_reduce_row_is_not_a_buy_to_act_on() -> None:
    """Since hk 8024 a held symbol gets a ``reduce`` row (the hk 8003 reduce rule).

    It starts a sell, never a buy: the issuer is buy-only and refuses it on its side,
    before it would look at the trigger. A held symbol the rule can say nothing about
    gets a reduce-side watch row, which is not active at all.
    """
    from app.services.level_plans import v2

    reduce = v2.derive_reduce(
        market="kr",
        target=Decimal("11000"),
        stop=Decimal("9500"),
        quantity=Decimal("150"),
        held_quantity=Decimal("150"),
        mock_only=True,
        cutoff_at=NOW - timedelta(minutes=8),
    )
    assert reduce.side == "reduce"
    row = plan_row(
        side=reduce.side,
        trigger_kind=reduce.trigger_kind,
        trigger_params=reduce.trigger_params,
        price_method=reduce.price_method,
        price_lower=reduce.price_lower,
        price_upper=reduce.price_upper,
        rule_version=reduce.rule_version,
    )
    with pytest.raises(LevelPlanRefused) as refused:
        check_row(row, now=NOW)
    assert refused.value.code == "side_not_supported"

    watch = v2.derive_reduce_watch(
        market="kr", mock_only=True, cutoff_at=NOW - timedelta(minutes=8)
    )
    row = plan_row(
        state="watch",
        reason_code="held_quantity_unknown",
        side=watch.side,
        trigger_kind=None,
        trigger_params=None,
        price_method=None,
        price_lower=None,
        price_upper=None,
    )
    with pytest.raises(LevelPlanRefused) as refused:
        check_row(row, now=NOW)
    assert refused.value.code == "row_not_active"


def test_the_accepted_buy_form_is_the_hk8003_rule() -> None:
    from app.services.execution_intent_gateway.level_plan_issuer import (
        PRICE_METHOD,
        TRIGGER_KIND,
    )
    from app.services.level_plans import trigger_rules

    assert TRIGGER_KIND == trigger_rules.BUY_TRIGGER_KIND
    assert PRICE_METHOD == trigger_rules.BUY_PRICE_METHOD
    from app.services.level_plans import vocabulary

    assert TRIGGER_KIND in vocabulary.TRIGGER_KINDS
    assert PRICE_METHOD in vocabulary.PRICE_METHODS


@pytest.mark.asyncio
async def test_a_batch_that_restates_the_plan_is_the_same_intent() -> None:
    """hk 8003: a restating batch stores a new row and keeps the version.

    A trigger arriving through either row is the same trigger. Keyed by the row it
    would mint a second intent (and so a second order).
    """
    harness = Harness(plan_row(plan_id=90001, plan_version=3))
    first = await harness.issue(plan_id=90001)
    restated = harness.table.add(plan_id=90007, plan_version=3, batch_id=4207)
    assert restated.plan_version == 3
    again = await harness.issue(plan_id=90007)

    assert again.created is False and again.intent_id == first.intent_id
    assert again.snapshot.level_plan_id == 90001  # bound to the first row issued
    assert len(harness.writer.stored) == 1
    assert harness.cancelled == []


@pytest.mark.asyncio
async def test_a_trigger_through_a_restated_row_never_cancels_the_live_order() -> None:
    harness = Harness(plan_row(plan_id=90001, plan_version=3))
    first = await harness.issue(plan_id=90001)
    harness.sent(first.intent_id, submit_key(first.intent_id), "5001")
    harness.evidence.working(submit_key(first.intent_id), "5001")
    harness.table.add(plan_id=90007, plan_version=3, batch_id=4207)

    result = await harness.issue(plan_id=90007)  # the same plan, restated

    assert result.created is False and result.intent_id == first.intent_id
    assert harness.cancelled == []


@pytest.mark.asyncio
async def test_a_changed_plan_is_a_new_version_and_replaces_the_working_order() -> None:
    harness = Harness(plan_row(plan_id=90001, plan_version=3))
    first = await harness.issue(plan_id=90001)
    harness.sent(first.intent_id, submit_key(first.intent_id), "5001")
    harness.evidence.working(submit_key(first.intent_id), "5001")
    harness.table.add(plan_id=90008, plan_version=4)  # what the order does changed

    with pytest.raises(LevelPlanRefused) as stale:
        await harness.issue(plan_id=90001)
    assert stale.value.code == "plan_version_stale"
    with pytest.raises(LevelPlanRefused) as working:
        await harness.issue(plan_id=90008)
    assert working.value.code == "prior_order_working"
    assert harness.cancelled == [
        cancel_key(first.intent_id, submit_key(first.intent_id))
    ]


@pytest.mark.asyncio
async def test_the_expiry_is_the_earlier_of_the_plan_and_the_days_close() -> None:
    far = Harness(plan_row(valid_until=datetime(2026, 12, 8, 14, 59, tzinfo=UTC)))
    intent = (await far.issue()).intent
    assert intent is not None
    assert intent.expires_at == CLOSE
    assert intent.expires_at - NOW <= MAX_INTENT_LIFETIME

    near = Harness(plan_row(valid_until=datetime(2026, 12, 2, 4, 0, tzinfo=UTC)))
    intent = (await near.issue()).intent
    assert intent is not None
    assert intent.expires_at == datetime(2026, 12, 2, 4, 0, tzinfo=UTC)


@pytest.mark.asyncio
async def test_a_second_delivery_returns_the_stored_intent_even_if_fills_moved() -> (
    None
):
    harness = Harness(plan_row(plan_id=90001, plan_version=3))
    first = await harness.issue()
    assert first.created is True and first.intent is not None
    stored = harness.store.intents[first.intent_id]

    # An earlier order fills more between the two deliveries. A recomputation
    # would change the intent; the stored one is returned as it is.
    second = await harness.issue()
    assert second.created is False and second.intent is None
    assert second.intent_id == first.intent_id
    assert second.snapshot == stored
    assert len(harness.writer.stored) == 1


@pytest.mark.asyncio
async def test_a_superseded_plan_does_not_resurface_its_stored_intent() -> None:
    harness = Harness(plan_row(plan_id=90001, plan_version=3))
    first = await harness.issue()
    assert first.created is True
    harness.table.add(plan_id=90002)
    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue(plan_id=90001)
    assert refused.value.code == "plan_version_stale"


# --- the entry order ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_entry_order_depends_on_the_intent_only() -> None:
    harness = Harness(plan_row())
    result = await harness.issue()
    child = trigger_child(result.snapshot)
    assert child.idempotency_key == submit_key(result.intent_id)
    assert child.idempotency_key == f"lps:{result.intent_id}"
    assert (child.quantity, child.limit_price_krw) == (150, 10_000)
    # The same intent always yields the same child, byte for byte.
    assert trigger_child(result.snapshot) == child
    other = await Harness(plan_row(plan_id=90009, plan_version=1)).issue(plan_id=90009)
    assert trigger_child(other.snapshot).idempotency_key != child.idempotency_key


def test_the_kis_mock_account_ref_is_the_keyed_digest_and_never_invented(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.config import settings
    from app.services.execution_intent_gateway.level_plan_issuer import (
        kis_mock_account_ref,
    )
    from app.services.mandate.account_ref import derive_account_ref

    monkeypatch.setattr(settings, "kis_mock_account_no", "50123456-01")
    monkeypatch.setattr(settings, "SECRET_KEY", "a-test-secret")
    ref = kis_mock_account_ref()
    assert ref == derive_account_ref("kis_mock", "50123456-01", secret="a-test-secret")
    assert ref is not None and ref.startswith("acct_") and len(ref) == 5 + 32
    # Another account or another secret is another identity.
    monkeypatch.setattr(settings, "kis_mock_account_no", "50123457-01")
    assert kis_mock_account_ref() != ref
    # No account number, or no secret to key it with: refused, never a constant.
    monkeypatch.setattr(settings, "kis_mock_account_no", None)
    assert kis_mock_account_ref() is None
    monkeypatch.setattr(settings, "kis_mock_account_no", "50123456-01")
    monkeypatch.setattr(settings, "SECRET_KEY", "")
    assert kis_mock_account_ref() is None


def test_the_cancel_key_names_the_intent_and_its_target() -> None:
    intent_id = uuid4()
    assert cancel_key(intent_id, "lps:a") == cancel_key(intent_id, "lps:a")
    assert cancel_key(intent_id, "lps:a") != cancel_key(intent_id, "lps:b")
    assert cancel_key(intent_id, "lps:a") != cancel_key(uuid4(), "lps:a")
    assert len(cancel_key(intent_id, "x" * 300)) <= 128


# --- an existing order is read before anything is cancelled or issued ----------------


@pytest.mark.asyncio
async def test_an_unreadable_prior_order_blocks_with_no_cancel_and_no_intent() -> None:
    harness = Harness(plan_row(plan_id=90001, plan_version=3))
    old = await _prior_intent(harness, plan_id=80001, version=1)
    harness.table.rows[80001] = replace(harness.table.rows[80001], plan_version=1)
    # The send was journaled and its outcome is not known: no ledger row either.
    harness.sent(
        old, "lps:old-order-key", "5001", state=ChildState.UNCERTAIN, numbered=False
    )

    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue(plan_id=90001)
    assert refused.value.code == "prior_order_status_unknown"
    assert refused.value.detail["intents"][0]["intent_id"] == str(old)
    assert refused.value.detail["intents"][0]["unresolved"][0]["reason"] == (
        UnresolvedReason.NO_LEDGER_EVIDENCE.value
    )
    assert harness.cancelled == []
    assert [e for e in harness.events if e.startswith("store:")] == [f"store:{old}"]


@pytest.mark.asyncio
async def test_a_working_prior_order_is_read_then_cancelled_once_and_nothing_is_issued() -> (
    None
):
    harness = Harness(plan_row(plan_id=90001, plan_version=3))
    old = await _prior_intent(harness, plan_id=80001, version=1)
    harness.sent(old, "lps:old-order-key", "5001")
    harness.evidence.working("lps:old-order-key", "5001")
    harness.events.clear()

    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue(plan_id=90001)
    assert refused.value.code == "prior_order_working"
    key = cancel_key(old, "lps:old-order-key")
    assert harness.cancelled == [key]
    assert refused.value.detail["cancels"] == [f"{key}:accepted"]
    assert refused.value.detail["working"] == [
        {"intent_id": str(old), "idempotency_key": "lps:old-order-key"}
    ]
    # The status read comes before the cancel; no new intent was stored.
    assert harness.events.index(f"read:{old}") < harness.events.index(f"cancel:{key}")
    assert not any(e.startswith("store:") for e in harness.events)


@pytest.mark.asyncio
async def test_without_a_cancel_sender_the_working_order_is_only_reported() -> None:
    harness = Harness(plan_row(plan_id=90001, plan_version=3))
    old = await _prior_intent(harness, plan_id=80001, version=1)
    harness.sent(old, "lps:old-order-key", "5001")
    harness.evidence.working("lps:old-order-key", "5001")
    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue(plan_id=90001, cancel=False)
    assert refused.value.code == "prior_order_working"
    assert refused.value.detail["cancels"] == []
    assert harness.cancelled == []


@pytest.mark.asyncio
async def test_a_journal_cancel_accepted_is_not_a_settled_order() -> None:
    harness = Harness(plan_row(plan_id=90001, plan_version=3))
    old = await _prior_intent(harness, plan_id=80001, version=1)
    harness.sent(old, "lps:old-order-key", "5001")
    harness.store.children.append(
        ChildSnapshot(
            child_id=99,
            idempotency_key=cancel_key(old, "lps:old-order-key"),
            request_digest="digest-cancel",
            action="cancel",
            target_idempotency_key="lps:old-order-key",
            quantity=None,
            limit_price_krw=None,
            state=ChildState.ACCEPTED,
            refusal_reason=None,
            broker_order_id="5001",
            result=None,
            created_at=SENT_AT,
        )
    )
    harness.store._intent_of_child[99] = old
    # The ledger row still shows the order open: only it can settle the order.
    harness.evidence.working("lps:old-order-key", "5001")

    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue(plan_id=90001)
    assert refused.value.code == "prior_intent_unsettled"
    assert refused.value.detail == {"intents": [str(old)]}
    assert harness.cancelled == []


@pytest.mark.asyncio
async def test_a_confirmed_cancel_settles_the_order_and_the_new_intent_is_issued() -> (
    None
):
    harness = Harness(plan_row(plan_id=90001, plan_version=3))
    old = await _prior_intent(harness, plan_id=80001, version=1)
    harness.sent(old, "lps:old-order-key", "5001")
    harness.evidence.settled("lps:old-order-key", "5001")
    result = await harness.issue(plan_id=90001)
    assert result.created is True and result.prior_filled_quantity == 0
    assert harness.cancelled == []


@pytest.mark.asyncio
async def test_remainder_handling_subtracts_the_execution_ledger_fills() -> None:
    harness = Harness(plan_row(plan_id=90001, plan_version=3))
    old = await _prior_intent(harness, plan_id=80001, version=1)
    harness.sent(old, "lps:old-order-key", "5001")
    harness.evidence.settled("lps:old-order-key", "5001", filled=40)
    result = await harness.issue(plan_id=90001)
    assert result.prior_filled_quantity == 40
    assert result.intent is not None
    assert result.intent.max_quantity == 110
    assert result.intent.max_notional_krw == 1_100_000
    assert result.intent.inventory.max_position_after == 110


@pytest.mark.asyncio
async def test_a_fully_filled_plan_has_no_remainder_to_issue() -> None:
    harness = Harness(plan_row(plan_id=90001, plan_version=3, quantity=Decimal("40")))
    old = await _prior_intent(harness, plan_id=80001, version=1)
    harness.sent(old, "lps:old-order-key", "5001", quantity=40)
    harness.evidence.settled("lps:old-order-key", "5001", filled=40)
    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue(plan_id=90001)
    assert refused.value.code == "no_remaining_quantity"


@pytest.mark.asyncio
async def test_fills_of_another_batch_day_do_not_reduce_the_remainder() -> None:
    harness = Harness(plan_row(plan_id=90001, plan_version=3))
    old = await _prior_intent(harness, plan_id=80001, version=1)
    harness.table.rows[80001] = replace(
        harness.table.rows[80001], session_date=DAY - timedelta(days=1)
    )
    harness.sent(old, "lps:old-order-key", "5001")
    harness.evidence.settled("lps:old-order-key", "5001", filled=40)
    result = await harness.issue(plan_id=90001)
    assert result.prior_filled_quantity == 0


@pytest.mark.asyncio
async def test_a_prior_intent_that_never_sent_is_not_read() -> None:
    harness = Harness(plan_row(plan_id=90001, plan_version=3))
    await _prior_intent(harness, plan_id=80001, version=1)
    assert (await harness.issue(plan_id=90001)).created is True
    assert harness.evidence.reads == []


@pytest.mark.asyncio
async def test_a_prior_intent_whose_submit_was_never_sent_is_not_an_order() -> None:
    """A ``not_sent`` submit is proven unsent (the gateway's ``order_roots`` skips it):
    nothing to read, cancel or wait for. It must not block the next version."""
    harness = Harness(plan_row(plan_id=90001, plan_version=3))
    old = await _prior_intent(harness, plan_id=80001, version=1)
    harness.sent(
        old, "lps:old-order-key", "5001", state=ChildState.NOT_SENT, numbered=False
    )
    harness.events.clear()

    result = await harness.issue(plan_id=90001)

    assert result.created is True and result.prior_filled_quantity == 0
    assert harness.cancelled == []
    # nothing left of that intent to read: its evidence is not even requested
    assert not any(e.startswith("read:") for e in harness.events)


@pytest.mark.asyncio
async def test_a_never_sent_child_is_dropped_but_a_sent_one_beside_it_still_counts() -> (
    None
):
    harness = Harness(plan_row(plan_id=90001, plan_version=3))
    old = await _prior_intent(harness, plan_id=80001, version=1)
    harness.sent(old, "lps:never", "5001", state=ChildState.NOT_SENT, numbered=False)
    harness.sent(old, "lps:old-order-key", "5002")
    harness.evidence.working("lps:old-order-key", "5002")

    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue(plan_id=90001)
    assert refused.value.code == "prior_order_working"
    assert harness.cancelled == [cancel_key(old, "lps:old-order-key")]


@pytest.mark.asyncio
async def test_a_daily_plan_intent_on_the_same_identity_blocks_too() -> None:
    harness = Harness(plan_row(plan_id=90001, plan_version=3))
    daily = intent_snapshot(intent_id=uuid4(), symbol=SYMBOL)
    harness.store.intents[daily.intent_id] = replace(
        daily,
        schema_version=3,
        plan_account_ref=ACCOUNT,
        plan_venue="KRX",
        plan_version=1,
    )
    harness.sent(daily.intent_id, "daily-submit-1", "7001")
    harness.evidence.working("daily-submit-1", "7001")
    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue(plan_id=90001)
    assert refused.value.code == "prior_order_working"
    assert [e for e in harness.events if e.startswith("read:")] == [
        f"read:{daily.intent_id}"
    ]
    # Its order is another binding's: reported, never cancelled by this issuer.
    assert harness.cancelled == []
    assert refused.value.detail["cancels"] == []
    assert refused.value.detail["blocked"] == [
        {
            "intent_id": str(daily.intent_id),
            "idempotency_key": "daily-submit-1",
            "reason": OTHER_BINDING,
        }
    ]


@pytest.mark.asyncio
async def test_one_foreign_working_order_stops_the_cancel_of_our_own_too() -> None:
    harness = Harness(plan_row(plan_id=90001, plan_version=3))
    old = await _prior_intent(harness, plan_id=80001, version=1)
    harness.sent(old, "lps:old-order-key", "5001")
    harness.evidence.working("lps:old-order-key", "5001")
    daily = intent_snapshot(intent_id=uuid4(), symbol=SYMBOL)
    harness.store.intents[daily.intent_id] = replace(
        daily,
        schema_version=3,
        plan_account_ref=ACCOUNT,
        plan_venue="KRX",
        plan_version=1,
    )
    harness.sent(daily.intent_id, "daily-submit-1", "7001")
    harness.evidence.working("daily-submit-1", "7001")
    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue(plan_id=90001)
    assert refused.value.code == "prior_order_working"
    # A partial replacement helps nobody: nothing is cancelled.
    assert harness.cancelled == []


@pytest.mark.asyncio
async def test_an_order_the_ledger_has_not_recorded_is_not_cancelled() -> None:
    """Journal accepted, no ledger row yet.

    The forwarder refuses a follow-up cancel with ``followup_order_not_in_ledger``
    and the gateway would journal that refusal as ``uncertain`` under the
    deterministic key: the cancel could never be sent again and the symbol would
    stay at ``prior_order_status_unknown`` for good. So nothing is sent.
    """
    harness = Harness(plan_row(plan_id=90001, plan_version=3))
    old = await _prior_intent(harness, plan_id=80001, version=1)
    harness.sent(old, "lps:old-order-key", "5001")  # accepted; no ledger evidence
    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue(plan_id=90001)
    assert refused.value.code == "prior_order_status_unknown"
    assert refused.value.detail["blocked"] == [
        {
            "intent_id": str(old),
            "idempotency_key": "lps:old-order-key",
            "reason": "ledger_row_missing",
        }
    ]
    assert harness.cancelled == []
    assert not any(e.startswith("store:") and str(old) not in e for e in harness.events)


@pytest.mark.asyncio
async def test_an_unissuable_row_cancels_nothing_and_reads_no_order() -> None:
    harness = Harness(
        plan_row(plan_id=90001, plan_version=3, rule_version="level plan v1")
    )
    old = await _prior_intent(harness, plan_id=80001, version=1)
    harness.sent(old, "lps:old-order-key", "5001")
    harness.evidence.working("lps:old-order-key", "5001")
    harness.events.clear()
    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue(plan_id=90001)
    assert refused.value.code == "intent_invalid"
    # Decided before any status read: an intent that cannot be issued must not
    # cost the working order it would have replaced.
    assert harness.cancelled == []
    assert not any(e.startswith(("read:", "cancel:")) for e in harness.events)


@pytest.mark.asyncio
async def test_an_unissuable_row_over_the_cap_still_cancels_nothing() -> None:
    """mergewake #2885: the cap waits for the remainder, but nothing else may.

    600 x 10,000 is over the cap, which a partial fill could still cure, so the cap
    is the one refusal left to the final build. A row that is invalid for another
    reason must not slip past the early check behind it: it can never be issued, and
    the working order it would replace must not be cancelled for it.
    """
    harness = Harness(
        plan_row(
            plan_id=90001,
            plan_version=3,
            quantity=Decimal("600"),
            rule_version="level plan v1",
        )
    )
    old = await _prior_intent(harness, plan_id=80001, version=1)
    harness.sent(old, "lps:old-order-key", "5001", quantity=200)
    harness.evidence.working("lps:old-order-key", "5001")
    harness.events.clear()

    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue(plan_id=90001)

    assert refused.value.code == "intent_invalid"
    assert harness.cancelled == []
    assert not any(e.startswith(("read:", "cancel:")) for e in harness.events)


@pytest.mark.asyncio
async def test_a_limit_price_over_the_cap_is_refused_before_any_cancel() -> None:
    """One share already exceeds the cap: no remainder can cure it."""
    harness = Harness(
        plan_row(
            plan_id=90001,
            plan_version=3,
            quantity=Decimal("3"),
            price_lower=Decimal("6000000"),
            price_upper=Decimal("6000000"),
            trigger_params={"price": "6000000"},
            invalidation_price=Decimal("5500000"),
        )
    )
    old = await _prior_intent(harness, plan_id=80001, version=1)
    harness.sent(old, "lps:old-order-key", "5001", quantity=200)
    harness.evidence.working("lps:old-order-key", "5001")
    harness.events.clear()

    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue(plan_id=90001)

    assert refused.value.code == "notional_cap_exceeded"
    assert harness.cancelled == []
    assert not any(e.startswith(("read:", "cancel:")) for e in harness.events)


@pytest.mark.asyncio
async def test_the_notional_cap_is_decided_after_the_remainder_is_known() -> None:
    """600 x 10,000 is over the cap; a settled partial fill of 200 brings it under."""
    harness = Harness(plan_row(plan_id=90001, plan_version=3, quantity=Decimal("600")))
    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue(plan_id=90001)
    assert refused.value.code == "notional_cap_exceeded"

    harness = Harness(plan_row(plan_id=90001, plan_version=3, quantity=Decimal("600")))
    old = await _prior_intent(harness, plan_id=80001, version=1)
    harness.sent(old, "lps:old-order-key", "5001", quantity=200)
    harness.evidence.settled("lps:old-order-key", "5001", filled=200)
    result = await harness.issue(plan_id=90001)
    assert result.intent is not None and result.intent.max_quantity == 400


# --- when a cancel would be accepted -----------------------------------------------------


def _blocker_children(order_no: str | None = "5001", *, state=ChildState.ACCEPTED):
    return [
        ChildSnapshot(
            child_id=1,
            idempotency_key="lps:k",
            request_digest="d",
            action="submit",
            target_idempotency_key=None,
            quantity=10,
            limit_price_krw=10_000,
            state=state,
            refusal_reason=None,
            broker_order_id=order_no,
            result=None,
            created_at=SENT_AT,
        )
    ]


def _blocker(row: LedgerOrder | None, *, rows=None, order_no: str | None = "5001"):
    evidence = LedgerEvidence(
        orders_by_root={}
        if row is None and rows is None
        else {"lps:k": tuple(rows if rows is not None else (row,))}
    )
    return cancel_blocker(
        _blocker_children(order_no), evidence, WorkingOrder("lps:k", 10_000, 10)
    )


def _ledger_row(**kw: Any) -> LedgerOrder:
    values: dict[str, Any] = {
        "order_no": "5001",
        "status": "accepted",
        "lifecycle_state": "accepted",
        "filled_qty": 0,
    }
    values.update(kw)
    return LedgerOrder(**values)


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        (_ledger_row(), None),
        (_ledger_row(lifecycle_state="submitted"), None),
        (_ledger_row(lifecycle_state="pending"), None),
        (_ledger_row(order_no="0005001"), None),  # leading zeros are the same order
        (_ledger_row(lifecycle_state="fill", filled_qty=4), None),
        (_ledger_row(lifecycle_state="fill", filled_qty=10), "remainder_unknown"),
        (_ledger_row(lifecycle_state="fill", filled_qty=None), "remainder_unknown"),
        (_ledger_row(lifecycle_state="cancelled"), "ledger_row_not_open"),
        (_ledger_row(lifecycle_state="expired"), "ledger_row_not_open"),
        (_ledger_row(lifecycle_state="reconciled"), "ledger_row_not_open"),
        (_ledger_row(order_no="5002"), "ledger_order_number_mismatch"),
        (_ledger_row(order_no=None), "ledger_order_number_mismatch"),
    ],
)
def test_a_cancel_is_sent_only_when_the_forwarder_would_accept_it(
    row: LedgerOrder, expected: str | None
) -> None:
    assert _blocker(row) == expected


@pytest.mark.parametrize(
    "row",
    [
        _ledger_row(),
        _ledger_row(lifecycle_state="submitted"),
        _ledger_row(lifecycle_state="pending"),
        _ledger_row(lifecycle_state="fill", filled_qty=4),
        _ledger_row(lifecycle_state="fill", filled_qty=10),
        _ledger_row(lifecycle_state="fill", filled_qty=None),
        _ledger_row(lifecycle_state="cancelled"),
        _ledger_row(lifecycle_state="expired"),
        _ledger_row(order_no="5002"),
    ],
)
def test_whenever_the_issuer_would_cancel_the_forwarder_accepts(
    row: LedgerOrder,
) -> None:
    """The issuer's precondition implies the real forwarder's ``followup_refusal``.

    A cancel the forwarder refuses is journaled ``uncertain`` and never retried, so
    the issuer must never send one. The ledger mapping is built the way the
    forwarder reads it (``resolve_mock_order_for_cancel``): remainder = ordered
    quantity less the fill the row's own ``_derive_shadow_fill`` reports.
    """
    from app.mcp_server.tooling.kis_mock_ledger import _derive_shadow_fill
    from app.services.execution_intent_gateway.kis_mock_forwarder import (
        followup_refusal,
        order_correlation_id,
    )
    from app.services.execution_intent_gateway.store import IntentJournal

    if _blocker(row) is not None:
        return  # not sent: nothing for the forwarder to refuse
    intent = intent_snapshot(symbol=SYMBOL)
    children = _blocker_children()
    detail = {} if row.filled_qty is None else {"attributed_fill_qty": row.filled_qty}
    ledger_row = SimpleNamespace(
        lifecycle_state=row.lifecycle_state, last_reconcile_detail=detail
    )
    _, remaining, _ = _derive_shadow_fill(ledger_row, 10.0)
    ledger_order = {
        "symbol": intent.symbol,
        "side": intent.side,
        "instrument_type": "equity_kr",
        "lifecycle_state": row.lifecycle_state,
        "correlation_id": order_correlation_id("lps:k"),
        "remaining_quantity": remaining,
    }
    assert (
        followup_refusal(
            intent,
            journal=IntentJournal(intent=intent, children=tuple(children)),
            target_key="lps:k",
            broker_order_id="5001",
            ledger_order=ledger_order,
        )
        is None
    )


def test_a_missing_or_doubled_ledger_row_or_an_unnumbered_order_blocks() -> None:
    assert _blocker(None) == "ledger_row_missing"
    assert _blocker(None, rows=(_ledger_row(), _ledger_row())) == "ledger_row_ambiguous"
    assert _blocker(_ledger_row(), order_no=None) == "order_not_numbered"
    assert (
        cancel_blocker([], LedgerEvidence(), WorkingOrder("lps:missing", 10_000, 10))
        == "order_not_numbered"
    )


# --- the pure assessment ---------------------------------------------------------------


def _status(
    *, reconciled: bool = True, order: bool = False, filled: int | None = 0, **kw: Any
) -> PriorStatus:
    reconciliation = Reconciliation(
        reconciled=reconciled,
        order=WorkingOrder("lps:k", 10_000, 10) if order else None,
        filled_qty=filled if reconciled else None,
        unresolved=(
            ()
            if reconciled
            else (
                Unresolved("lps:k", "uncertain", UnresolvedReason.NO_LEDGER_EVIDENCE),
            )
        ),
    )
    return PriorStatus(
        intent_id=uuid4(),
        reconciliation=reconciliation,
        same_lineage=kw.get("same_lineage", True),
        unsettled=kw.get("unsettled", False),
    )


def test_assess_prior_sorts_the_four_outcomes() -> None:
    assert assess_prior([]).filled_quantity == 0
    unknown = assess_prior([_status(reconciled=False), _status(filled=5)])
    assert len(unknown.unknown) == 1 and unknown.filled_quantity is None
    working = assess_prior([_status(order=True)])
    assert len(working.working) == 1 and working.working[0][1] == "lps:k"
    unsettled = assess_prior([_status(unsettled=True)])
    assert len(unsettled.unsettled) == 1
    # A working order is not also counted as unsettled.
    both = assess_prior([_status(order=True, unsettled=True)])
    assert len(both.working) == 1 and both.unsettled == ()


def test_only_the_same_lineage_counts_toward_the_remainder() -> None:
    mixed = assess_prior(
        [_status(filled=30), _status(filled=12, same_lineage=False), _status(filled=5)]
    )
    assert mixed.filled_quantity == 35


# --- the SQL store writes the same binding ---------------------------------------------


class _Session:
    def __init__(self, digest: str) -> None:
        self.digest = digest
        self.statements: list[Any] = []

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, *_: Any) -> None:
        return None

    async def execute(self, statement: Any) -> None:
        self.statements.append(statement)

    async def scalar(self, _statement: Any) -> str:
        return self.digest

    async def commit(self) -> None:
        return None


@pytest.mark.asyncio
async def test_the_sql_store_writes_the_binding_columns() -> None:
    from app.services.execution_intent_gateway.store import SqlAlchemyGatewayStore

    harness = Harness(plan_row())
    intent = (await harness.issue()).intent
    assert intent is not None
    session = _Session(contract_digest(intent))
    store = SqlAlchemyGatewayStore(lambda: session)  # type: ignore[arg-type,return-value]
    await store.store_intent(intent, now=NOW)

    [statement] = session.statements
    values = statement.compile().params
    assert values["level_plan_id"] == 90001
    assert values["level_plan_batch_id"] == 4101
    assert values["scoring_run_id"] == SCORING_RUN
    assert values["level_plan_side"] == "buy"
    assert values["plan_version"] == 3
    assert values["plan_account_ref"] == ACCOUNT
    assert (values["plan_venue"], values["plan_session"]) == ("KRX", "krx_regular")
    assert values["invalidation_price_krw"] == 9_400
    assert values["schema_version"] == 3 and values["symbol"] == SYMBOL
    assert "plan_head_id" not in values and "plan_row_key" not in values
    assert DAY_TEXT == "20261202"  # the fixture day used by the order-day keys


# --- the SQL guard reads the newest level plan version --------------------------------


class _Scalar:
    def __init__(self, value: Any) -> None:
        self.value = value

    def scalar(self) -> Any:
        return self.value


class _VersionSession:
    """Answers the ``max(plan_version)`` read and records what it was asked."""

    def __init__(self, latest: int | None) -> None:
        self.latest = latest
        self.params: list[dict[str, Any]] = []

    async def execute(self, _statement: Any, params: dict[str, Any]) -> _Scalar:
        self.params.append(params)
        return _Scalar(self.latest)


@pytest.mark.asyncio
async def test_the_sql_guard_reads_the_newest_level_plan_version_of_the_symbol() -> (
    None
):
    from app.services.execution_intent_gateway.plan_binding import (
        KisMockLedgerSettlement,
        SqlPlanFacts,
        plan_refusal,
    )

    harness = Harness(plan_row(plan_version=3))
    snapshot = (await harness.issue()).snapshot
    facts = SqlPlanFacts(KisMockLedgerSettlement())

    session = _VersionSession(latest=4)
    latest = await facts.latest_change_seq(session, snapshot)  # type: ignore[arg-type]
    assert latest == 4
    assert session.params == [{"market": "kr", "symbol": SYMBOL}]
    refusal = plan_refusal(
        snapshot, action="submit", latest_change_seq=latest, prior_unsettled=False
    )
    assert refusal is not None and refusal.value == "plan_version_stale"

    current = await facts.latest_change_seq(_VersionSession(latest=3), snapshot)  # type: ignore[arg-type]
    assert (
        plan_refusal(
            snapshot, action="submit", latest_change_seq=current, prior_unsettled=False
        )
        is None
    )
    # No version at all (or an unmapped venue) cannot be the row the intent was
    # issued from: it is stale, not trusted.
    nothing = await facts.latest_change_seq(_VersionSession(latest=None), snapshot)  # type: ignore[arg-type]
    assert nothing is None
    unmapped = replace(snapshot, plan_venue="NXT")
    assert await facts.latest_change_seq(_VersionSession(latest=3), unmapped) is None  # type: ignore[arg-type]
