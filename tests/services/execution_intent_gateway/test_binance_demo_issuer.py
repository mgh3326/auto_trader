"""hk 8793 acceptance items 1 and 3 — issuing intents from a ``binance`` plan row.

Item 1: buy rows and reduce legs, latest plan version, registry stage, expiry, cash
from the demo's free USDT, LOT_SIZE floor, MIN_NOTIONAL, PRICE tick, the lock-step
per-order cap, USDT units. Item 3: a reduce proves its position from the demo account
(free + locked base asset) and never sells more than the proven fills.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest

from app.schemas.execution_intent import MAX_BINANCE_DEMO_NOTIONAL_E8, e8_to_usdt
from app.services.execution_intent_gateway import binance_demo_issuer as issuer
from app.services.execution_intent_gateway.binance_demo_issuer import (
    BinanceIssueRefused,
    BinanceIssueRequest,
    Holding,
    issue_binance_intent,
)
from app.services.level_plans import trigger_rules
from tests.services.execution_intent_gateway.binance_demo_support import (
    ACCOUNT_REF,
    FILTERS,
    NOW,
    FakeLock,
    FakeReads,
    FakeSource,
    FakeWriter,
    binance_intent,
    plan_row,
    reduce_plan_row,
)

pytestmark = pytest.mark.unit


async def _issue(row, request=None, *, reads=None, source=None, writer=None, lock=None):
    writer = writer or FakeWriter()
    result = await issue_binance_intent(
        source or FakeSource(),
        reads or FakeReads(),
        writer,
        row=row,
        request=request or BinanceIssueRequest(plan_id=row.plan_id),
        now=NOW,
        lock=lock,
    )
    return result, writer


async def _refused(row, request=None, **kw) -> BinanceIssueRefused:
    with pytest.raises(BinanceIssueRefused) as raised:
        await _issue(row, request, **kw)
    return raised.value


def quote(bid: str, depth: str = "1", *, age: int = 1) -> trigger_rules.Quote:
    return trigger_rules.Quote(
        session="crypto_24h",
        venue="BINANCE",
        observed_at=NOW - timedelta(seconds=age),
        best_bid=Decimal(bid),
        bid_depth=Decimal(depth),
    )


# ---------------------------------------------------------------- item 1: buy
@pytest.mark.asyncio
async def test_a_buy_row_issues_an_exchange_valid_usdt_intent() -> None:
    result, writer = await _issue(plan_row())
    (intent,) = writer.stored
    assert result.created and result.journal_key == f"lps:{result.intent_id}"
    assert intent.account == "binance_spot_demo" and intent.side == "buy"
    # LOT_SIZE floors 0.0021234 to 0.00212; PRICE tick floors 50000.004 to 50000.00.
    assert intent.max_quantity_decimal == "0.00212000"
    assert e8_to_usdt(intent.limit_price_usdt_e8) == "50000"
    assert result.limit_price_usdt == "50000" and result.order_price_usdt == "50000"
    assert intent.max_notional_usdt_e8 == 106 * 10**8  # 0.00212 x 50000 USDT
    assert intent.level_plan.invalidation_price_e8 == 48_000 * 10**8
    assert intent.inventory.position_at_authorization == "0.01000000"
    assert intent.expires_at <= NOW + timedelta(days=1)


@pytest.mark.asyncio
async def test_the_same_trigger_twice_is_one_intent() -> None:
    first, writer = await _issue(plan_row())
    again, _ = await _issue(
        plan_row(), reads=FakeReads(existing=binance_intent(intent_id=first.intent_id))
    )
    assert not again.created and again.intent_id == first.intent_id


@pytest.mark.parametrize(
    ("row", "code"),
    [
        (plan_row(state="watch"), "row_not_active"),
        (plan_row(account_type=None), "row_not_v2"),
        (plan_row(account_type="live", mock_only=False), "account_type_not_demo"),
        (plan_row(market="kr"), "market_not_supported"),
        (plan_row(session="us_regular"), "session_not_supported"),
        (plan_row(valid_until=NOW - timedelta(seconds=1)), "row_expired"),
        (plan_row(trigger_kind="price_at_or_below"), "trigger_not_supported"),
        (plan_row(price_method="limit_zone"), "price_method_not_supported"),
        (plan_row(price_lower=Decimal("40000")), "price_zone_invalid"),
    ],
)
@pytest.mark.asyncio
async def test_row_checks(row, code) -> None:
    assert (await _refused(row)).code == code


@pytest.mark.asyncio
async def test_only_the_latest_plan_version_issues() -> None:
    refused = await _refused(plan_row(), source=FakeSource(latest=5))
    assert refused.code == "plan_version_stale"


@pytest.mark.asyncio
async def test_the_registry_stage_authorizes() -> None:
    assert (await _refused(plan_row(), reads=FakeReads(authorized=False))).code == (
        "strategy_not_live"
    )

    class Broken(FakeReads):
        async def strategy_authorized(self, strategy: str) -> bool:
            raise RuntimeError("registry unreadable")

    assert (await _refused(plan_row(), reads=Broken())).code == "strategy_unavailable"


@pytest.mark.asyncio
async def test_cash_is_the_demos_free_usdt_less_what_other_intents_hold() -> None:
    poor = FakeReads(usdt=Holding(free=Decimal("100"), locked=Decimal("400")))
    assert (await _refused(plan_row(), reads=poor)).code == "insufficient_cash"
    held = FakeReads(
        usdt=Holding(free=Decimal("300"), locked=Decimal("0")), reserved=250 * 10**8
    )
    assert (await _refused(plan_row(), reads=held)).code == "insufficient_cash"
    ok = FakeReads(
        usdt=Holding(free=Decimal("300"), locked=Decimal("0")), reserved=100 * 10**8
    )
    result, _ = await _issue(plan_row(), reads=ok)
    assert result.created


@pytest.mark.asyncio
async def test_exchange_filters_and_the_per_order_cap() -> None:
    tiny = plan_row(quantity=Decimal("0.000004"))
    assert (await _refused(tiny)).code == "quantity_below_lot"
    below = plan_row(quantity=Decimal("0.00009"))  # 4.5 USDT < MIN_NOTIONAL 5
    assert (await _refused(below)).code == "below_min_notional"
    huge = plan_row(quantity=Decimal("0.5"))  # 25,000 USDT > the 1,000 USDT cap
    assert (await _refused(huge)).code == "notional_cap_exceeded"
    assert 1_000 * 10**8 == MAX_BINANCE_DEMO_NOTIONAL_E8


@pytest.mark.asyncio
async def test_two_runners_never_trade_the_same_plan() -> None:
    assert (await _refused(plan_row(), reads=FakeReads(owned=True))).code == (
        "python_executor_owns_plan"
    )
    assert (await _refused(plan_row(), reads=FakeReads(unsettled=True))).code == (
        "prior_intent_unsettled"
    )


@pytest.mark.asyncio
async def test_a_distinct_strategy_id_is_used() -> None:
    _, writer = await _issue(plan_row())
    assert writer.stored[0].strategy == "level_plan_e1.level-plan-v2-rule-1"
    assert not writer.stored[0].strategy.startswith("level_plan.")


# --------------------------------------------------------------- item 1/3: reduce
def _reduce_request(leg: str, delivery: str, q=None) -> BinanceIssueRequest:
    return BinanceIssueRequest(plan_id=9, leg=leg, delivery=delivery, quote=q)


@pytest.mark.asyncio
async def test_a_triggered_target_leg_sells_at_the_bid_clamped_to_the_plan() -> None:
    result, writer = await _issue(
        reduce_plan_row(), _reduce_request("target", "trigger", quote("52100"))
    )
    (intent,) = writer.stored
    assert intent.side == "sell" and intent.level_plan.leg == "target"
    assert intent.level_plan.delivery == "trigger"
    assert result.order_price_usdt == "52000"  # clamped to the target, never above
    assert result.limit_price_usdt == "52000"
    assert intent.max_quantity_decimal == "0.00200000"


@pytest.mark.asyncio
async def test_a_stop_leg_sells_into_the_bid_but_never_below_the_floor() -> None:
    result, _ = await _issue(
        reduce_plan_row(), _reduce_request("stop", "trigger", quote("47900"))
    )
    assert result.order_price_usdt == "47900"
    gap, _ = await _issue(
        reduce_plan_row(), _reduce_request("stop", "trigger", quote("40000"))
    )
    assert gap.order_price_usdt == "47520"  # the protective floor, not the gap price
    assert gap.limit_price_usdt == "47520"


@pytest.mark.asyncio
async def test_a_trigger_that_has_not_fired_or_is_stale_issues_nothing() -> None:
    wait = await _refused(
        reduce_plan_row(), _reduce_request("target", "trigger", quote("50000"))
    )
    assert wait.code == "trigger_not_fired"
    stale = await _refused(
        reduce_plan_row(),
        _reduce_request("target", "trigger", quote("52100", age=30)),
    )
    assert stale.code == "trigger_not_fired"
    assert stale.detail["reason"] == "quote_stale"
    thin = await _refused(
        reduce_plan_row(),
        _reduce_request("target", "trigger", quote("52100", depth="0.0001")),
    )
    assert thin.detail["reason"] == "bid_depth_below_quantity"
    missing = await _refused(
        reduce_plan_row(), _reduce_request("target", "trigger", None)
    )
    assert missing.code == "trigger_required"


@pytest.mark.asyncio
async def test_a_resting_target_needs_no_quote_and_prices_at_the_target() -> None:
    result, _ = await _issue(reduce_plan_row(), _reduce_request("target", "pre_submit"))
    assert result.order_price_usdt == "52000"


@pytest.mark.asyncio
async def test_reduce_arguments_are_required_and_buy_takes_none() -> None:
    assert (await _refused(reduce_plan_row())).code == "leg_required"
    assert (
        await _refused(reduce_plan_row(), BinanceIssueRequest(plan_id=9, leg="target"))
    ).code == "delivery_mode_required"
    assert (
        await _refused(plan_row(), BinanceIssueRequest(plan_id=9, leg="target"))
    ).code == "delivery_not_applicable"


@pytest.mark.asyncio
async def test_the_position_is_the_demo_accounts_free_plus_locked_base_asset() -> None:
    reads = FakeReads(base=Holding(free=Decimal("0.01"), locked=Decimal("0.003")))
    _, writer = await _issue(
        reduce_plan_row(), _reduce_request("target", "pre_submit"), reads=reads
    )
    inventory = writer.stored[0].inventory
    assert inventory.position_at_authorization == "0.01300000"
    assert inventory.max_position_after == "0.01300000"
    assert inventory.min_position_after == "0.01100000"


@pytest.mark.asyncio
async def test_a_reduce_never_sells_more_than_the_proven_fills() -> None:
    # The plan wants 0.002 and the account holds 0.01, but only 0.0015 is proven.
    reads = FakeReads(proven=Decimal("0.0015"))
    _, writer = await _issue(
        reduce_plan_row(), _reduce_request("target", "pre_submit"), reads=reads
    )
    assert writer.stored[0].max_quantity_decimal == "0.00150000"
    # Free base asset binds too (part of it is locked in other orders).
    locked = FakeReads(base=Holding(free=Decimal("0.001"), locked=Decimal("0.009")))
    _, writer = await _issue(
        reduce_plan_row(), _reduce_request("target", "pre_submit"), reads=locked
    )
    assert writer.stored[0].max_quantity_decimal == "0.00100000"


@pytest.mark.asyncio
async def test_no_proven_fills_means_no_reduce() -> None:
    zero = FakeReads(proven=Decimal("0"))
    refused = await _refused(
        reduce_plan_row(), _reduce_request("target", "pre_submit"), reads=zero
    )
    assert refused.code == "no_remaining_quantity"

    class Unreadable(FakeReads):
        async def proven_net_quantity(self, symbol: str) -> Decimal:
            raise RuntimeError("ledger unreadable")

    refused = await _refused(
        reduce_plan_row(),
        _reduce_request("target", "pre_submit"),
        reads=Unreadable(),
    )
    assert refused.code == "position_unproven"


@pytest.mark.asyncio
async def test_each_leg_is_its_own_intent() -> None:
    target, _ = await _issue(reduce_plan_row(), _reduce_request("target", "pre_submit"))
    stop, _ = await _issue(
        reduce_plan_row(), _reduce_request("stop", "trigger", quote("47900"))
    )
    assert target.intent_id != stop.intent_id
    assert issuer.strategy_of(reduce_plan_row()).startswith("level_plan_e1.")


def test_refusal_codes_are_closed() -> None:
    with pytest.raises(ValueError):
        BinanceIssueRefused("made_up_code")
    assert FILTERS.quote_asset == "USDT"


# ------------------------------------------------ review findings (mergewake)
@pytest.mark.asyncio
async def test_a_row_of_an_older_batch_does_not_issue() -> None:
    """The symbol's newest version is not enough: the row must be in the batch the
    read API serves now (a later batch may have dropped the symbol)."""
    refused = await _refused(plan_row(), reads=FakeReads(current_batch=False))
    assert refused.code == "plan_version_stale"


@pytest.mark.asyncio
async def test_a_buy_holds_the_account_lock_from_the_cash_read_to_the_commit() -> None:
    lock = FakeLock()
    _, writer = await _issue(plan_row(), lock=lock)
    assert lock.held == [ACCOUNT_REF] and lock.checked == 1 and len(writer.stored) == 1


@pytest.mark.asyncio
async def test_a_busy_or_lost_account_lock_stores_nothing() -> None:
    for lock in (FakeLock(busy=True), FakeLock(lost=True)):
        writer = FakeWriter()
        refused = await _refused(plan_row(), lock=lock, writer=writer)
        assert refused.code == "account_busy" and writer.stored == []


@pytest.mark.asyncio
async def test_a_reduce_needs_no_funding_lock() -> None:
    lock = FakeLock(busy=True)
    result, _ = await _issue(
        reduce_plan_row(), _reduce_request("target", "pre_submit"), lock=lock
    )
    assert result.created and lock.held == []


@pytest.mark.asyncio
async def test_sql_ownership_read_binds_the_json_version_as_text() -> None:
    from unittest.mock import AsyncMock, MagicMock

    from app.services.execution_intent_gateway.binance_demo_reads import (
        SqlBinanceDemoReads,
    )

    async def scalar(statement, parameters):
        # PostgreSQL infers text from the ->> operand. asyncpg rejects integer
        # values before returning a row, even when the venue has no orders.
        assert parameters["version"] == "4"
        return True

    session = MagicMock()
    session.execute = AsyncMock()
    session.rollback = AsyncMock()
    session.scalar = AsyncMock(side_effect=scalar)
    scope = MagicMock()
    scope.__aenter__.return_value = session
    assert await SqlBinanceDemoReads(lambda: scope).executor_owns_plan("BTCUSDT", 4)


@pytest.mark.asyncio
async def test_existing_reduce_refuses_a_different_delivery_mode() -> None:
    from tests.services.execution_intent_gateway.binance_demo_support import (
        reduce_intent,
    )

    reads = FakeReads(existing=reduce_intent(level_plan_delivery="pre_submit"))
    result, writer = await _issue(
        reduce_plan_row(), _reduce_request("target", "pre_submit"), reads=reads
    )
    assert not result.created and not writer.stored
    refusal = await _refused(
        reduce_plan_row(), _reduce_request("target", "trigger"), reads=reads
    )
    assert refusal.code == "delivery_mode_conflict"


@pytest.mark.asyncio
async def test_unrepresentable_trigger_price_refuses_without_storing() -> None:
    writer = FakeWriter()
    denied = await _refused(
        reduce_plan_row(),
        _reduce_request("stop", "trigger", quote("47900.000000001")),
        writer=writer,
    )
    assert denied.code == "price_zone_invalid" and not writer.stored


@pytest.mark.asyncio
async def test_buy_snapshots_reservations_before_free_cash() -> None:
    class SettlingReads(FakeReads):
        settled = False

        async def holding(self, asset):
            if asset == "USDT":
                amount = Holding(
                    free=Decimal(0 if self.settled else 110), locked=Decimal(0)
                )
                self.settled = True
                return amount
            return await super().holding(asset)

        async def reserved_notional_e8(self, *, now, exclude):
            return 0 if self.settled else 110 * 10**8

    denied = await _refused(plan_row(), reads=SettlingReads(), lock=FakeLock())
    assert denied.code == "insufficient_cash"


@pytest.mark.asyncio
async def test_equivalent_restatement_keeps_the_existing_intent() -> None:
    class RestatedReads(FakeReads):
        async def batch_is_current(self, batch_id):
            return batch_id == 4

        async def plan_is_current(self, symbol, plan_version, side):
            return (symbol, plan_version, side) == ("BTCUSDT", 4, "buy")

    original = plan_row(batch_id=3)
    before, _ = await _issue(original)
    result, writer = await _issue(
        original,
        reads=RestatedReads(existing=binance_intent(intent_id=before.intent_id)),
    )
    assert result.intent_id == before.intent_id
    assert result.journal_key == before.journal_key and not result.created
    assert not writer.stored


@pytest.mark.asyncio
async def test_manual_root_refuses_issuance_and_existing_intent_replay() -> None:
    for existing in (None, binance_intent()):
        denied = await _refused(
            plan_row(), reads=FakeReads(manual_root=True, existing=existing)
        )
        assert denied.code == "binance_demo_symbol_has_manual_root"


@pytest.mark.asyncio
async def test_manual_root_committed_before_writer_remains_closed_refusal() -> None:
    from app.services.execution_intent_gateway.store import IntentNotStorable

    class LateManualRoot(FakeWriter):
        async def store_intent(self, intent, *, now):
            raise IntentNotStorable("binance_demo_symbol_has_manual_root")

    denied = await _refused(plan_row(), writer=LateManualRoot())
    assert denied.code == "binance_demo_symbol_has_manual_root"
