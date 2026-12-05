"""hk 8354 — level plan issuance for ``toss_live`` (US regular session).

Fake-backed. The schedule and every refusal keep the issuer's one code path; the
Toss row is only the US shape of it: whole USD cents in the ``*_krw`` fields and
whole shares, settled by terminal Toss order detail rather than by a mock ledger.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest

from app.schemas.execution_intent import TossLiveLevelPlanIntentV3
from app.services.execution_intent_gateway.decisions import ChildSnapshot, ChildState
from app.services.execution_intent_gateway.level_plan_funding_io import parse_cents
from app.services.execution_intent_gateway.level_plan_issuer import (
    REFUSAL_CODES,
    IssueRequest,
    LevelPlanRefused,
    build_level_plan_intent,
    check_reduce_row,
    check_row,
    issue_level_plan_intent,
    reserved_for_account,
    us_session_close,
)
from app.services.execution_intent_gateway.level_plan_source import (
    MARKET_OF_VENUE,
    LevelPlanRow,
)
from app.services.execution_intent_gateway.plan_binding import (
    snapshot_of_level_plan,
)
from app.services.execution_intent_gateway.toss_live_final_fill import (
    TossSettled,
    toss_order_ids_of,
)
from tests.services.execution_intent_gateway.level_plan_support import (
    DAY,
    NOW,
    FakeCash,
    FakeEvidence,
    FakeSource,
    LevelTable,
    MemoryWriter,
    fake_close,
    make_funding,
    plan_row,
)
from tests.services.execution_intent_gateway.support import MemoryGatewayStore

pytestmark = pytest.mark.unit

#: The refusal codes this file exercises; the closed-vocabulary test imports it.
TOSS_REFUSALS = frozenset(
    {
        "account_not_supported",
        "account_type_not_live",
        "strategy_not_live",
        "strategy_unavailable",
        "toss_live_us_disabled",
        "price_not_whole_cent",
        "stage_one_cap_exceeded",
        "market_not_supported",
        "venue_not_supported",
        "session_not_supported",
        "symbol_invalid",
    }
)

TOSS_ACCOUNT_REF = "acct_" + "c" * 32
TOSS_SYMBOL = "AAPL"
#: 11:00 ET on a Wednesday: the XNYS regular session is open and its day is 12-02.
NOW_TOSS = datetime(2026, 12, 2, 16, 0, tzinfo=UTC)


def toss_row(**overrides: Any) -> LevelPlanRow:
    """A live US regular-session buy row. Plan prices are US dollars, as stored."""
    values: dict[str, Any] = {
        "market": "us",
        "symbol": TOSS_SYMBOL,
        "session": "us_regular",
        "venue": "US",
        "account_type": "live",
        "side": "buy",
        "mock_only": False,
        "trigger_kind": "ask_at_or_below",
        "trigger_params": {"price": "149.50"},
        "price_method": "limit_at_plan",
        "price_lower": Decimal("149.50"),
        "price_upper": Decimal("152.00"),
        "invalidation_price": Decimal("141.00"),
        "quantity": Decimal("7"),
        "valid_until": datetime(2026, 12, 8, 20, 59, tzinfo=UTC),
        "scoring_rank": 1,
        "scoring_score": "0.9",
    }
    values.update(overrides)
    return plan_row(**values)


class FakeToss:
    """Registry stage and Toss settlement: ``live`` and ``settled`` by root."""

    def __init__(self, *, live: bool = True, error: bool = False) -> None:
        self.live = live
        self.error = error
        #: Fills by Toss order id; a root is settled only when its id is here.
        self.filled_by_order: dict[str, int] = {}
        self.strategy_reads: list[tuple[str, str]] = []
        self.orders_seen: list[dict[str, str]] = []

    async def strategy_live(self, strategy: str, *, market: str) -> bool:
        self.strategy_reads.append((strategy, market))
        if self.error:
            raise RuntimeError("registry down")
        return self.live

    async def settled(self, orders: Mapping[str, str]) -> Mapping[str, TossSettled]:
        self.orders_seen.append(dict(orders))
        return {
            root: TossSettled(root, self.filled_by_order[order_id])
            for root, order_id in orders.items()
            if order_id in self.filled_by_order
        }


class Harness:
    def __init__(self, *rows: Any, toss: FakeToss | None = None) -> None:
        self.table = LevelTable(*(rows or (toss_row(),)))
        self.store = MemoryGatewayStore(events=[])
        self.source = FakeSource(self.table, self.store)
        self.evidence = FakeEvidence()
        self.writer = MemoryWriter(self.store)
        self.cash = FakeCash(read_at=NOW_TOSS)
        self.funding = make_funding(self.cash, account="toss_live")
        self.toss = toss if toss is not None else FakeToss()

    async def cancel(self, child: Any) -> Any:
        raise AssertionError("a Toss live prior order is never cancelled")

    async def issue(self, plan_id: int = 90001, **request: Any) -> Any:
        fields: dict[str, Any] = {
            "plan_id": plan_id,
            "position": 0,
            "account_ref": TOSS_ACCOUNT_REF,
            "account": "toss_live",
        }
        fields.update(request)
        return await issue_level_plan_intent(
            self.source,
            self.evidence,
            self.writer,
            request=IssueRequest(**fields),
            now=NOW_TOSS,
            funding=self.funding,
            cancel=self.cancel,
            session_close=us_session_close,
            toss=self.toss,
        )

    def prior(
        self,
        *,
        version: int = 2,
        state: ChildState = ChildState.ACCEPTED,
        key: str = "lps:prior",
        order_no: str | None = "toss-order-1",
    ) -> UUID:
        row = self.table.add(
            market="us",
            symbol=TOSS_SYMBOL,
            session="us_regular",
            venue="US",
            account_type="live",
            mock_only=False,
            trigger_params={"price": "149.50"},
            price_method="limit_at_plan",
            price_lower=Decimal("149.50"),
            price_upper=Decimal("152.00"),
            invalidation_price=Decimal("141.00"),
            quantity=Decimal("7"),
            plan_version=version,
        )
        self.table.rows[90001] = _replace(
            self.table.rows[90001], plan_version=version + 1
        )
        intent = build_level_plan_intent(
            row=row,
            parsed=check_row(row, now=NOW_TOSS, account="toss_live"),
            account_ref=TOSS_ACCOUNT_REF,
            position=0,
            prior_filled_quantity=0,
            issue_day=DAY,
            session_close=us_session_close(DAY)[1],
            account="toss_live",
        )
        self.store.intents[intent.intent_id] = snapshot_of_level_plan(intent)
        child = ChildSnapshot(
            child_id=len(self.store.children) + 1,
            idempotency_key=key,
            request_digest="d",
            action="submit",
            target_idempotency_key=None,
            quantity=intent.max_quantity,
            limit_price_krw=intent.limit_price_krw,
            state=state,
            refusal_reason=None,
            broker_order_id=order_no,
            result=None,
            created_at=NOW,
        )
        self.store.children.append(child)
        self.store._intent_of_child[child.child_id] = intent.intent_id
        return intent.intent_id


def _replace(row: LevelPlanRow, **overrides: Any) -> LevelPlanRow:
    from dataclasses import replace

    return replace(row, **overrides)


# --- the shape ---------------------------------------------------------------------


def test_a_toss_row_issues_a_toss_live_us_intent_in_whole_cents() -> None:
    row = toss_row()
    parsed = check_row(row, now=NOW_TOSS, account="toss_live")
    # $149.50 and $152.00 are whole cents; the invalidation $141.00 too.
    assert (parsed.limit, parsed.ceiling, parsed.invalidation, parsed.approved) == (
        14950,
        15200,
        14100,
        7,
    )
    intent = build_level_plan_intent(
        row=row,
        parsed=parsed,
        account_ref=TOSS_ACCOUNT_REF,
        position=0,
        prior_filled_quantity=0,
        issue_day=DAY,
        session_close=us_session_close(DAY)[1],
        account="toss_live",
    )
    assert isinstance(intent, TossLiveLevelPlanIntentV3)
    assert (intent.account, intent.venue, intent.symbol) == (
        "toss_live",
        "us",
        TOSS_SYMBOL,
    )
    binding = intent.level_plan
    assert (binding.market, binding.venue, binding.session) == (
        "us",
        "US",
        "us_regular",
    )
    assert binding.invalidation_price_krw == 14100
    assert intent.limit_price_krw == 14950
    assert intent.max_quantity == 7
    assert intent.max_notional_krw == 7 * 14950
    assert intent.inventory.max_position_after == 7
    # The stored form carries the same binding (the gateway's snapshot).
    snapshot = snapshot_of_level_plan(intent)
    assert (snapshot.account, snapshot.plan_venue, snapshot.plan_session) == (
        "toss_live",
        "US",
        "us_regular",
    )
    assert snapshot.level_plan_leg is None and snapshot.level_plan_delivery is None


def test_a_fractional_quantity_is_refused() -> None:
    # US shares are whole. A plan asking for 7.5 is refused, never rounded down
    # into a smaller order than the plan's numbers.
    with pytest.raises(LevelPlanRefused) as refused:
        check_row(toss_row(quantity=Decimal("7.5")), now=NOW_TOSS, account="toss_live")
    assert refused.value.code == "quantity_not_whole"


@pytest.mark.asyncio
async def test_a_fractional_quantity_in_the_route_is_refused() -> None:
    harness = Harness(toss_row(quantity=Decimal("7.5")))
    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue()
    assert refused.value.code == "quantity_not_whole"
    assert harness.writer.stored == [] and harness.cash.reads == 0


def test_a_sub_cent_price_is_refused_not_rounded() -> None:
    # $149.505 cannot be a whole cent: refuse, never round down into a cheaper order.
    with pytest.raises(LevelPlanRefused) as refused:
        check_row(
            toss_row(price_lower=Decimal("149.505")), now=NOW_TOSS, account="toss_live"
        )
    assert refused.value.code == "price_not_whole_cent"


def test_a_us_row_is_not_issuable_for_the_kr_accounts() -> None:
    # The account-type check comes first: a *live* row is never a mock issuance.
    with pytest.raises(LevelPlanRefused) as refused:
        check_row(toss_row(), now=NOW_TOSS, account="kis_mock")
    assert refused.value.code == "account_type_not_mock"
    # With the account type right, the US market is still not a KR shape.
    mock_us = toss_row(account_type="mock", mock_only=True)
    with pytest.raises(LevelPlanRefused) as refused:
        check_row(mock_us, now=NOW_TOSS, account="kis_mock")
    assert refused.value.code == "market_not_supported"


def test_a_kr_row_is_not_issuable_for_the_toss_account() -> None:
    with pytest.raises(LevelPlanRefused) as refused:
        check_row(plan_row(), now=NOW_TOSS, account="toss_live")
    assert refused.value.code == "account_type_not_live"
    live_kr = plan_row(account_type="live", mock_only=False)
    with pytest.raises(LevelPlanRefused) as refused:
        check_row(live_kr, now=NOW_TOSS, account="toss_live")
    assert refused.value.code == "market_not_supported"


def test_the_toss_scope_names_its_own_symbol_venue_and_session() -> None:
    for values in (
        {"venue": "KRX"},
        {"session": "krx_regular"},
        {"symbol": "005930"},
        {"symbol": "brk.b"},
    ):
        with pytest.raises(LevelPlanRefused):
            check_row(toss_row(**values), now=NOW_TOSS, account="toss_live")


def test_a_toss_reduce_row_is_not_a_shape_the_toss_path_issues() -> None:
    with pytest.raises(LevelPlanRefused) as refused:
        check_reduce_row(toss_row(side="reduce"), now=NOW_TOSS, account="toss_live")
    assert refused.value.code == "side_not_supported"


def test_us_venue_maps_to_the_us_market_for_the_staleness_read() -> None:
    assert MARKET_OF_VENUE == {"KRX": "kr", "US": "us", "UPBIT": "upbit"}


# --- the stage-one order bound (hk 8217, in cents) ---------------------------------


def _toss_intent(row: LevelPlanRow) -> TossLiveLevelPlanIntentV3:
    intent = build_level_plan_intent(
        row=row,
        parsed=check_row(row, now=NOW_TOSS, account="toss_live"),
        account_ref=TOSS_ACCOUNT_REF,
        position=0,
        prior_filled_quantity=0,
        issue_day=DAY,
        session_close=us_session_close(DAY)[1],
        account="toss_live",
    )
    assert isinstance(intent, TossLiveLevelPlanIntentV3)
    return intent


def _priced_row(limit: str, quantity: str, **overrides: Any) -> LevelPlanRow:
    return toss_row(
        price_lower=Decimal(limit),
        price_upper=Decimal(limit),
        invalidation_price=Decimal(limit) - Decimal("1"),
        quantity=Decimal(quantity),
        **overrides,
    )


def test_the_stage_one_bound_is_floor_of_the_cap_over_the_limit() -> None:
    # $400 a share: floor(1,500 USD / 400 USD) = 3 whole shares fit; 4 do not.
    intent = _toss_intent(_priced_row("400", "3"))
    assert intent.max_quantity == 3
    assert intent.max_notional_krw == 120_000  # 3 x $400 in cents

    with pytest.raises(LevelPlanRefused) as refused:
        _toss_intent(_priced_row("400", "4"))
    assert refused.value.code == "stage_one_cap_exceeded"


def test_one_share_is_allowed_up_to_the_per_share_cap() -> None:
    intent = _toss_intent(_priced_row("1500", "1"))
    assert intent.max_quantity == 1
    assert intent.max_notional_krw == 150_000

    with pytest.raises(LevelPlanRefused) as refused:
        _toss_intent(_priced_row("1500.01", "1"))
    assert refused.value.code == "stage_one_cap_exceeded"


def test_the_schema_repeats_the_stage_one_bound() -> None:
    from pydantic import ValidationError

    payload = _toss_intent(_priced_row("100", "2")).model_dump()
    # quantity x limit is the order's bound; the intent's own ceiling may not be
    # looser than it. Each override is otherwise self-consistent, so only the
    # stage-one bound can refuse it.
    inventory = dict(payload["inventory"])
    for override in (
        {
            "max_quantity": 16,
            "max_notional_krw": 16 * 10_000,
            "inventory": {
                **inventory,
                "max_position_after": inventory["position_at_authorization"] + 16,
            },
        },
        {"max_notional_krw": 150_001},
    ):
        with pytest.raises(ValidationError, match="stage-one order bound"):
            TossLiveLevelPlanIntentV3.model_validate({**payload, **override})


def test_the_stage_one_bound_is_a_pinned_literal() -> None:
    from app.schemas.execution_intent import TOSS_LIVE_STAGE_ONE_NOTIONAL_CENTS

    # hk 8217: 1,500 USD, in the cents this account's fields carry.
    assert TOSS_LIVE_STAGE_ONE_NOTIONAL_CENTS == 150_000


# --- the issue path ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_registry_live_strategy_issues_the_toss_intent_and_stores_it() -> None:
    harness = Harness()
    result = await harness.issue()
    assert isinstance(result.intent, TossLiveLevelPlanIntentV3)
    assert harness.toss.strategy_reads == [("level_plan.level-plan-v1", "us")]
    assert result.snapshot.account == "toss_live"
    assert harness.writer.stored and harness.cash.reads == 1


@pytest.mark.asyncio
async def test_a_non_live_strategy_is_refused_and_nothing_is_stored() -> None:
    harness = Harness(toss=FakeToss(live=False))
    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue()
    assert refused.value.code == "strategy_not_live"
    assert harness.toss.strategy_reads == [("level_plan.level-plan-v1", "us")]
    assert harness.writer.stored == [] and harness.cash.reads == 0


@pytest.mark.asyncio
async def test_an_unreadable_registry_or_no_toss_facts_refuses() -> None:
    harness = Harness(toss=FakeToss(error=True))
    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue()
    assert refused.value.code == "strategy_unavailable"

    bare = Harness()
    with pytest.raises(LevelPlanRefused) as refused:
        await issue_level_plan_intent(
            bare.source,
            bare.evidence,
            bare.writer,
            request=IssueRequest(
                plan_id=90001,
                position=0,
                account_ref=TOSS_ACCOUNT_REF,
                account="toss_live",
            ),
            now=NOW,
            funding=bare.funding,
            session_close=fake_close,
        )
    assert refused.value.code == "strategy_unavailable"


@pytest.mark.asyncio
async def test_unknown_usd_cash_refuses_and_stores_nothing() -> None:
    harness = Harness()
    harness.cash.error = "cash_read_failed"
    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue()
    assert refused.value.code == "cash_unknown"
    assert refused.value.detail["reason"] == "cash_read_failed"
    assert harness.writer.stored == []


@pytest.mark.asyncio
async def test_cash_smaller_than_the_notional_is_not_funded() -> None:
    harness = Harness()
    harness.cash.krw = 7 * 14950 - 1
    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue()
    assert refused.value.code == "not_funded"
    assert harness.writer.stored == []


@pytest.mark.asyncio
async def test_a_superseded_version_issues_nothing() -> None:
    harness = Harness()
    harness.table.rows[90001] = _replace(harness.table.rows[90001], plan_version=2)
    harness.table.add(
        plan_version=3,
        market="us",
        symbol=TOSS_SYMBOL,
        session="us_regular",
        venue="US",
        account_type="live",
        mock_only=False,
        quantity=Decimal("7"),
    )
    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue()
    assert refused.value.code == "plan_version_stale"
    assert harness.writer.stored == []


@pytest.mark.asyncio
async def test_a_settled_prior_order_reduces_the_new_quantity() -> None:
    harness = Harness()
    harness.prior(key="lps:prior", order_no="toss-7")
    harness.toss.filled_by_order["toss-7"] = 3
    result = await harness.issue()
    assert result.intent.max_quantity == 7 - 3
    assert harness.toss.orders_seen[-1] == {"lps:prior": "toss-7"}


@pytest.mark.asyncio
async def test_an_acknowledged_order_with_an_empty_ledger_is_not_zero() -> None:
    # The prior order was acknowledged by the broker (SENT/ACCEPTED) but has no
    # terminal order detail: it may still fill, so the version stays refused.
    harness = Harness()
    harness.prior(state=ChildState.ACCEPTED, key="lps:prior", order_no="toss-9")
    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue()
    assert refused.value.code == "prior_intent_unsettled"
    assert harness.writer.stored == []


@pytest.mark.asyncio
async def test_an_uncertain_order_with_a_settled_order_detail_is_read_as_settled() -> (
    None
):
    harness = Harness()
    harness.prior(state=ChildState.UNCERTAIN, key="lps:prior", order_no="toss-11")
    harness.toss.filled_by_order["toss-11"] = 0  # canceled with no fill
    result = await harness.issue()
    assert result.intent.max_quantity == 7


@pytest.mark.asyncio
async def test_an_unreadable_toss_settlement_refuses() -> None:
    class Broken(FakeToss):
        async def settled(self, orders: Mapping[str, str]) -> Mapping[str, TossSettled]:
            raise RuntimeError("ledger down")

    harness = Harness(toss=Broken())
    harness.prior(key="lps:prior", order_no="toss-3")
    with pytest.raises(LevelPlanRefused) as refused:
        await harness.issue()
    assert refused.value.code == "prior_order_status_unknown"
    assert refused.value.detail["reason"] == "settlement_unreadable"


@pytest.mark.asyncio
async def test_the_reservation_read_holds_an_unsettled_toss_order_at_full_notional() -> (
    None
):
    harness = Harness()
    harness.prior(key="lps:prior", order_no="toss-5")
    book = await reserved_for_account(
        harness.source,
        harness.evidence,
        now=NOW_TOSS,
        account="toss_live",
        toss=harness.toss,
    )
    # No terminal detail: nothing consumed, the full notional is held.
    assert book.total_krw == 7 * 14950
    harness.toss.filled_by_order["toss-5"] = 2
    book = await reserved_for_account(
        harness.source,
        harness.evidence,
        now=NOW_TOSS,
        account="toss_live",
        toss=harness.toss,
    )
    # Once terminal detail settles the order the hold is released: the ledger and
    # the broker's detail agree that nothing more is working.
    assert book.total_krw == 0


@pytest.mark.asyncio
async def test_the_store_refuses_a_toss_intent_whose_version_was_superseded() -> None:
    """The insert re-reads the version under the publisher's symbol lock."""
    from app.services.execution_intent_gateway import store as store_module
    from app.services.execution_intent_gateway.store import (
        IntentNotStorable,
        SqlAlchemyGatewayStore,
    )

    harness = Harness()
    result = await harness.issue()
    assert result.snapshot.plan_version == 3
    assert result.intent is not None

    class _Result:
        def scalar(self) -> int:
            return 4  # the publisher committed a newer version meanwhile

    class FakeSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc: Any) -> bool:
            return False

        async def execute(self, *args: Any, **kwargs: Any) -> Any:
            return _Result()

        async def scalar(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("the insert must not run for a stale version")

        async def commit(self) -> None:
            raise AssertionError("nothing may be committed")

    store = SqlAlchemyGatewayStore(  # type: ignore[arg-type]
        lambda: FakeSession(),
        environment={"EXECUTION_INTENT_GATEWAY_TOSS_LIVE_US_ENABLED": "true"},
    )
    assert store_module.IntentNotStorable is IntentNotStorable
    # The version check runs before the strategy read, so the refusal is the stale
    # one regardless of the registry.
    with pytest.raises(IntentNotStorable) as refused:
        await store.store_intent(result.intent, now=NOW_TOSS)
    assert str(refused.value) == "plan_version_stale"


# --- settlement identity ----------------------------------------------------------


def test_each_root_carries_the_order_id_of_the_child_that_sent_it() -> None:
    children = (
        ChildSnapshot(
            child_id=1,
            idempotency_key="lps:a",
            request_digest="d",
            action="submit",
            target_idempotency_key=None,
            quantity=1,
            limit_price_krw=100,
            state=ChildState.ACCEPTED,
            refusal_reason=None,
            broker_order_id="order-a",
            result=None,
            created_at=NOW,
        ),
        ChildSnapshot(
            child_id=2,
            idempotency_key="lpx:b",
            request_digest="d",
            action="cancel",
            target_idempotency_key="lps:a",
            quantity=None,
            limit_price_krw=None,
            state=ChildState.ACCEPTED,
            refusal_reason=None,
            broker_order_id=None,
            result=None,
            created_at=NOW,
        ),
    )
    assert toss_order_ids_of(children, {"lps:a"}) == {"lps:a": "order-a"}
    not_sent = _replace_child(children[0], state=ChildState.NOT_SENT)
    assert toss_order_ids_of((not_sent,), {"lps:a"}) == {"lps:a": ""}


def _replace_child(child: ChildSnapshot, **overrides: Any) -> ChildSnapshot:
    from dataclasses import replace

    return replace(child, **overrides)


# --- the account's unit ------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_reply_in_another_currency_is_unknown_cash() -> None:
    from types import SimpleNamespace

    from app.services.execution_intent_gateway.level_plan_funding import CashUnknown
    from app.services.execution_intent_gateway.level_plan_funding_io import (
        TossLiveCashReader,
    )

    class Client:
        def __init__(self, currency: str) -> None:
            self.currency = currency
            self.closed = False

        async def buying_power(self, *, currency: str):
            return SimpleNamespace(
                currency=self.currency, cash_buying_power=Decimal("100000")
            )

        async def aclose(self) -> None:
            self.closed = True

    usd = Client("USD")
    read = await TossLiveCashReader(client=usd, clock=lambda: NOW_TOSS).read()
    assert read.orderable_krw == 10_000_000  # 100,000 USD in cents
    # An injected client is the caller's: the reader does not close it.
    assert usd.closed is False

    # A KRW reply must never be read as USD cash.
    with pytest.raises(CashUnknown) as refused:
        await TossLiveCashReader(client=Client("KRW"), clock=lambda: NOW_TOSS).read()
    assert refused.value.reason == "cash_value_invalid"


def test_usd_cash_is_read_in_whole_cents_and_a_sub_cent_balance_is_unknown() -> None:
    from app.services.execution_intent_gateway.level_plan_funding import CashUnknown

    assert parse_cents(Decimal("1234.56")) == 123456
    assert parse_cents(Decimal("0")) == 0
    for value in (
        Decimal("10.005"),
        Decimal("-1"),
        Decimal("NaN"),
        Decimal("sNaN"),
        Decimal("Infinity"),
        "abc",
        None,
    ):
        with pytest.raises(CashUnknown) as refused:
            parse_cents(value)
        assert refused.value.reason in ("cash_value_invalid",)


def test_the_us_session_close_is_the_xnys_regular_close() -> None:
    # 2026-12-02 is a Wednesday: the regular session closes at 16:00 ET (21:00 UTC).
    status, close = us_session_close(date(2026, 12, 2))
    assert status == "open"
    assert close == datetime(2026, 12, 2, 21, 0, tzinfo=UTC)
    # Thanksgiving Friday 2026-11-27 is an early close at 13:00 ET (18:00 UTC).
    status, close = us_session_close(date(2026, 11, 27))
    assert status == "open" and close == datetime(2026, 11, 27, 18, 0, tzinfo=UTC)
    assert us_session_close(date(2026, 12, 5))[0] == "closed"  # a Saturday


def test_the_toss_issue_day_is_the_new_york_date() -> None:
    from app.services.execution_intent_gateway.level_plan_issuer import scope_for

    # 02:30 UTC on 2026-12-02 is 21:30 ET on 2026-12-01.
    moment = datetime(2026, 12, 2, 2, 30, tzinfo=UTC)
    from zoneinfo import ZoneInfo

    toss_day = moment.astimezone(ZoneInfo(scope_for("toss_live").day_zone)).date()
    kr_day = moment.astimezone(ZoneInfo(scope_for("kis_live").day_zone)).date()
    assert toss_day == date(2026, 12, 1)
    assert kr_day == date(2026, 12, 2)


def test_the_toss_window_is_bounded_by_the_plan_expiry_and_the_xnys_close() -> None:
    row = toss_row(valid_until=datetime(2026, 12, 20, tzinfo=UTC))
    parsed = check_row(row, now=NOW_TOSS, account="toss_live")
    intent = build_level_plan_intent(
        row=row,
        parsed=parsed,
        account_ref=TOSS_ACCOUNT_REF,
        position=0,
        prior_filled_quantity=0,
        issue_day=date(2026, 12, 2),
        session_close=us_session_close(date(2026, 12, 2))[1],
        account="toss_live",
    )
    assert intent.expires_at == datetime(2026, 12, 2, 21, 0, tzinfo=UTC)


def test_the_new_refusals_are_in_the_closed_vocabulary() -> None:
    assert TOSS_REFUSALS <= REFUSAL_CODES


def test_a_session_close_caller_overrides_the_toss_calendar() -> None:
    from app.services.execution_intent_gateway.level_plan_issuer import (
        session_close_for,
    )

    given = fake_close
    assert session_close_for("toss_live", DAY, given) == given(DAY)
    assert session_close_for("toss_live", DAY, us_session_close) == us_session_close(
        DAY
    )
