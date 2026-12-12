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

from app.schemas.execution_intent import MAX_BINANCE_DEMO_NOTIONAL_E8
from app.services.execution_intent_gateway import binance_demo_issuer as issuer
from app.services.execution_intent_gateway.binance_demo_issuer import (
    BinanceIssueRefused,
    BinanceIssueRequest,
    Holding,
    issue_binance_intent,
)
from app.services.level_plans import trigger_rules
from tests.services.execution_intent_gateway.binance_demo_support import (
    FILTERS,
    NOW,
    FakeReads,
    FakeSource,
    FakeWriter,
    binance_intent,
    plan_row,
    reduce_intent,
    reduce_plan_row,
)
from tests.services.execution_intent_gateway.level_plan_support import FakeLock

pytestmark = pytest.mark.unit


@pytest.fixture(autouse=True)
def _enable_buy_cutover(monkeypatch):
    monkeypatch.setenv("EXECUTION_INTENT_GATEWAY_BINANCE_DEMO_BUYS_ENABLED", "true")


async def _issue(row, request=None, *, reads=None, source=None, writer=None):
    writer = writer or FakeWriter()
    result = await issue_binance_intent(
        source or FakeSource(),
        reads or FakeReads(),
        writer,
        row=row,
        request=request
        or (
            _reduce_request("target", "trigger", quote("52100"))
            if row.side == "reduce"
            else BinanceIssueRequest(plan_id=row.plan_id)
        ),
        now=NOW,
        lock=FakeLock(),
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


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [None, "false", "True", " true"])
async def test_buy_issuance_requires_exact_cutover_gate(monkeypatch, value):
    name = "EXECUTION_INTENT_GATEWAY_BINANCE_DEMO_BUYS_ENABLED"
    if value is None:
        monkeypatch.delenv(name)
    else:
        monkeypatch.setenv(name, value)
    writer = FakeWriter()
    result = await _refused(plan_row(), writer=writer)
    assert result.code == "binance_demo_buys_disabled"
    assert not writer.stored


@pytest.mark.asyncio
async def test_buy_issuance_yields_to_legacy_exposure_from_another_version():
    writer = FakeWriter()
    result = await _refused(
        plan_row(), writer=writer, reads=FakeReads(python_open_exposure=True)
    )
    assert result.code == "python_executor_owns_plan"
    assert not writer.stored


@pytest.mark.asyncio
async def test_buy_issuance_floors_lot_size_and_accounts_for_held_cash() -> None:
    cash = Holding(Decimal("107"), Decimal(0))
    result, writer = await _issue(
        plan_row(), reads=FakeReads(usdt=cash, reserved=10**8)
    )
    assert Decimal(result.max_quantity_decimal) == Decimal("0.00212")
    assert Decimal(result.order_price_usdt) == Decimal("50000")
    assert writer.stored[0].max_notional_usdt_e8 == 106 * 10**8
    refusal = await _refused(plan_row(), reads=FakeReads(usdt=cash, reserved=10**8 + 1))
    assert refusal.code == "insufficient_cash"


@pytest.mark.asyncio
async def test_buy_reissue_returns_the_existing_authorization() -> None:
    result, writer = await _issue(
        plan_row(), reads=FakeReads(existing=binance_intent())
    )
    assert not result.created and result.order_price_usdt is None
    assert writer.stored == []


@pytest.mark.parametrize("field", ["price_lower", "sell_target_price"])
@pytest.mark.asyncio
async def test_buy_refuses_its_off_grid_plan_prices(field) -> None:
    row = plan_row()
    writer = FakeWriter()
    off_grid = getattr(row, field) + Decimal("0.001")
    refusal = await _refused(plan_row(**{field: off_grid}), writer=writer)
    assert refusal.code == "plan_price_off_exchange_grid"
    assert writer.stored == []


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
        (reduce_plan_row(price_lower=Decimal("49000")), "price_zone_invalid"),
    ],
)
@pytest.mark.asyncio
async def test_row_checks(row, code) -> None:
    assert (await _refused(row)).code == code


@pytest.mark.asyncio
async def test_only_the_latest_plan_version_issues() -> None:
    refused = await _refused(reduce_plan_row(), source=FakeSource(latest=5))
    assert refused.code == "plan_version_stale"


@pytest.mark.asyncio
async def test_the_registry_stage_authorizes() -> None:
    assert (
        await _refused(reduce_plan_row(), reads=FakeReads(authorized=False))
    ).code == ("strategy_not_live")

    class Broken(FakeReads):
        async def strategy_authorized(self, strategy: str) -> bool:
            raise RuntimeError("registry unreadable")

    assert (
        await _refused(reduce_plan_row(), reads=Broken())
    ).code == "strategy_unavailable"


@pytest.mark.asyncio
async def test_exchange_filters_and_the_per_order_cap() -> None:
    tiny = reduce_plan_row(quantity=Decimal("0.000004"))
    assert (await _refused(tiny)).code == "quantity_below_lot"
    below = reduce_plan_row(quantity=Decimal("0.00009"))  # 4.5 USDT < MIN_NOTIONAL 5
    assert (await _refused(below)).code == "below_min_notional"
    huge = reduce_plan_row(quantity=Decimal("0.5"))  # 25,000 USDT > the 1,000 USDT cap
    _, writer = await _issue(
        huge,
        _reduce_request("target", "trigger", quote("52100")),
        reads=FakeReads(proven=Decimal("1"), base=Holding(Decimal("1"), Decimal(0))),
    )
    assert writer.stored[0].max_quantity_decimal == "0.01923000"
    assert writer.stored[0].max_notional_usdt_e8 <= MAX_BINANCE_DEMO_NOTIONAL_E8


@pytest.mark.asyncio
async def test_two_runners_never_trade_the_same_plan() -> None:
    assert (await _refused(reduce_plan_row(), reads=FakeReads(owned=True))).code == (
        "python_executor_owns_plan"
    )
    assert (
        await _refused(reduce_plan_row(), reads=FakeReads(unsettled=True))
    ).code == ("prior_intent_unsettled")


@pytest.mark.asyncio
async def test_a_distinct_strategy_id_is_used() -> None:
    _, writer = await _issue(reduce_plan_row())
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
async def test_resting_target_is_closed() -> None:
    denied = await _refused(reduce_plan_row(), _reduce_request("target", "pre_submit"))
    assert denied.code == "delivery_not_applicable"


@pytest.mark.asyncio
async def test_reduce_arguments_are_required_and_buy_takes_none() -> None:
    assert (
        await _refused(reduce_plan_row(), BinanceIssueRequest(plan_id=9))
    ).code == "leg_required"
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
        reduce_plan_row(),
        _reduce_request("target", "trigger", quote("52100")),
        reads=reads,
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
        reduce_plan_row(),
        _reduce_request("target", "trigger", quote("52100")),
        reads=reads,
    )
    assert writer.stored[0].max_quantity_decimal == "0.00150000"
    # Free base asset binds too (part of it is locked in other orders).
    locked = FakeReads(base=Holding(free=Decimal("0.001"), locked=Decimal("0.009")))
    _, writer = await _issue(
        reduce_plan_row(),
        _reduce_request("target", "trigger", quote("52100")),
        reads=locked,
    )
    assert writer.stored[0].max_quantity_decimal == "0.00100000"


@pytest.mark.asyncio
async def test_no_proven_fills_means_no_reduce() -> None:
    zero = FakeReads(proven=Decimal("0"))
    refused = await _refused(
        reduce_plan_row(),
        _reduce_request("target", "trigger", quote("52100")),
        reads=zero,
    )
    assert refused.code == "no_remaining_quantity"

    class Unreadable(FakeReads):
        async def e1_position(self, symbol: str, account_ref: str):
            raise RuntimeError("ledger unreadable")

    refused = await _refused(
        reduce_plan_row(),
        _reduce_request("target", "trigger", quote("52100")),
        reads=Unreadable(),
    )
    assert refused.code == "position_unproven"


@pytest.mark.asyncio
async def test_each_leg_is_its_own_intent() -> None:
    target, _ = await _issue(
        reduce_plan_row(), _reduce_request("target", "trigger", quote("52100"))
    )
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
    refused = await _refused(reduce_plan_row(), reads=FakeReads(current_batch=False))
    assert refused.code == "plan_version_stale"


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
async def test_equivalent_restatement_keeps_the_existing_intent() -> None:
    class RestatedReads(FakeReads):
        async def batch_is_current(self, batch_id):
            return batch_id == 4

        async def plan_is_current(self, symbol, plan_version, side):
            return (symbol, plan_version, side) == ("BTCUSDT", 4, "reduce")

    original = reduce_plan_row(batch_id=3)
    before, _ = await _issue(original)
    result, writer = await _issue(
        original,
        reads=RestatedReads(existing=reduce_intent(intent_id=before.intent_id)),
    )
    assert result.intent_id == before.intent_id
    assert result.journal_key == before.journal_key and not result.created
    assert not writer.stored


@pytest.mark.asyncio
async def test_manual_root_refuses_issuance_and_existing_intent_replay() -> None:
    for existing in (None, reduce_intent()):
        denied = await _refused(
            reduce_plan_row(), reads=FakeReads(manual_root=True, existing=existing)
        )
        assert denied.code == "binance_demo_symbol_has_manual_root"


@pytest.mark.asyncio
async def test_manual_root_committed_before_writer_remains_closed_refusal() -> None:
    from app.services.execution_intent_gateway.store import IntentNotStorable

    class LateManualRoot(FakeWriter):
        async def store_intent(self, intent, *, now):
            raise IntentNotStorable("binance_demo_symbol_has_manual_root")

    denied = await _refused(reduce_plan_row(), writer=LateManualRoot())
    assert denied.code == "binance_demo_symbol_has_manual_root"


@pytest.mark.parametrize(
    ("override", "leg", "bid"),
    [
        ({"sell_target_price": "45.46"}, "target", "45.50"),
        ({"price_lower": "39.901"}, "stop", "40"),
    ],
    ids=["watchlist-minimum", "protective-floor"],
)
@pytest.mark.asyncio
async def test_off_grid_plan_price_refuses_without_issuing(override, leg, bid) -> None:
    from dataclasses import replace

    prices = {
        "sell_target_price": Decimal("45.50"),
        "stop_price": Decimal("40"),
        "price_lower": Decimal("39.9"),
        "price_upper": Decimal("45.50"),
        **{field: Decimal(value) for field, value in override.items()},
    }
    row = reduce_plan_row(
        quantity=Decimal("1"),
        **prices,
        trigger_params={
            **reduce_plan_row().trigger_params,
            "target_price": str(prices["sell_target_price"]),
            "stop_price": str(prices["stop_price"]),
        },
    )
    reads = FakeReads(
        filters_value=replace(
            FILTERS, tick_size=Decimal("0.10"), min_price=Decimal("0.10")
        ),
        base=Holding(Decimal("1"), Decimal(0)),
        proven=Decimal("1"),
    )
    writer = FakeWriter()
    denied = await _refused(
        row, _reduce_request(leg, "trigger", quote(bid)), reads=reads, writer=writer
    )
    assert denied.code == "plan_price_off_exchange_grid"
    assert writer.stored == []


@pytest.mark.parametrize(
    ("leg", "bid", "historical_ceiling", "expected_price", "other_prices"),
    [
        ("target", "45.50", "45.501", "45.5", {}),
        ("stop", "40", "45.501", "40", {}),
        ("stop", "40", "39.951", "39.9", {"price_upper": "39.951"}),
        ("target", "45.50", "45.501", "45.5", {"price_lower": "39.901"}),
        ("stop", "40", "45.501", "40", {"sell_target_price": "45.51"}),
    ],
    ids=[
        "target",
        "stop",
        "stop-bounded-by-ceiling",
        "target-unused-stop-floor",
        "stop-unused-target",
    ],
)
@pytest.mark.asyncio
async def test_off_grid_historical_ceiling_allows_legal_exit(
    leg,
    bid,
    historical_ceiling,
    expected_price,
    other_prices,
) -> None:
    from dataclasses import replace

    class WithEntryCeiling(FakeReads):
        async def e1_position(self, symbol, account_ref):
            position = await super().e1_position(symbol, account_ref)
            return replace(position, exit_price_ceiling=Decimal(historical_ceiling))

    prices = {
        "sell_target_price": Decimal("45.50"),
        "stop_price": Decimal("40"),
        "price_lower": Decimal("39.9"),
        "price_upper": Decimal("45.50"),
        **{field: Decimal(value) for field, value in other_prices.items()},
    }
    row = reduce_plan_row(
        quantity=Decimal("1"),
        **prices,
        trigger_params={
            **reduce_plan_row().trigger_params,
            "target_price": str(prices["sell_target_price"]),
            "stop_price": "40",
        },
    )
    reads = WithEntryCeiling(
        filters_value=replace(
            FILTERS, tick_size=Decimal("0.10"), min_price=Decimal("0.10")
        ),
        base=Holding(Decimal("1"), Decimal(0)),
        proven=Decimal("1"),
    )
    issued, writer = await _issue(
        row, _reduce_request(leg, "trigger", quote(bid)), reads=reads
    )
    assert issued.created and len(writer.stored) == 1
    assert issued.order_price_usdt == expected_price
    assert Decimal(issued.order_price_usdt) <= Decimal(historical_ceiling)


@pytest.mark.asyncio
async def test_stop_with_off_grid_plan_prices_refuses_before_limits_collapse() -> None:
    from dataclasses import replace

    row = reduce_plan_row(
        quantity=Decimal("1000"),
        sell_target_price=Decimal("0.0129"),
        stop_price=Decimal("0.0121"),
        price_lower=Decimal("0.011979"),
        price_upper=Decimal("0.0129"),
        trigger_params={
            **reduce_plan_row().trigger_params,
            "target_price": "0.0129",
            "stop_price": "0.0121",
        },
    )
    reads = FakeReads(
        filters_value=replace(
            FILTERS, tick_size=Decimal("0.001"), min_price=Decimal("0.001")
        ),
        base=Holding(Decimal("1000"), Decimal(0)),
        proven=Decimal("1000"),
    )
    denied = await _refused(
        row, _reduce_request("stop", "trigger", quote("0.012")), reads=reads
    )
    assert denied.code == "plan_price_off_exchange_grid"


@pytest.mark.asyncio
async def test_aligned_floor_that_wire_cannot_represent_refuses_without_rounding() -> (
    None
):
    from dataclasses import replace

    price = Decimal("45.500000001")
    row = reduce_plan_row(
        quantity=Decimal("1"),
        sell_target_price=price,
        stop_price=Decimal("40"),
        price_lower=Decimal("39.9"),
        price_upper=price,
        trigger_params={
            **reduce_plan_row().trigger_params,
            "target_price": str(price),
            "stop_price": "40",
        },
    )
    reads = FakeReads(
        filters_value=replace(FILTERS, tick_size=Decimal("0.000000001")),
        base=Holding(Decimal("1"), Decimal(0)),
        proven=Decimal("1"),
    )
    writer = FakeWriter()
    denied = await _refused(
        row,
        _reduce_request("target", "trigger", quote(str(price))),
        reads=reads,
        writer=writer,
    )
    assert denied.code == "price_zone_invalid"
    assert writer.stored == []
