"""USD-M order evidence fixtures.

https://developers.binance.com/docs/derivatives/usds-margined-futures/trade/rest-api/Query-Order
"""

from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from scripts.binance_usdm_live_pilot import (
    ReadinessError,
    assert_limits_locked,
    send,
    size_entry,
    status,
    terminal_evidence,
)

pytestmark = pytest.mark.unit


def test_stage1_caps_are_pinned():
    from scripts import binance_usdm_live_pilot as module

    assert (module.ENTRY_CAP, module.FILL_HALT, module.DAILY_LOSS) == (
        Decimal(120),
        Decimal(126),
        Decimal(100),
    )
    assert module.MAX_POSITIONS == 4
    # P4 sizing is its own cap; the TREND leg cap stays at 60.
    assert module.entry_target(Decimal("0.3")) == Decimal(120)
    assert module.entry_target(Decimal("1.2")) == Decimal(60)


def test_entry_quantity_is_floored_under_buffered_cap():
    assert_limits_locked()
    assert size_entry(Decimal(120), Decimal(100), Decimal(".01")) == Decimal("1.17")
    assert size_entry(Decimal(10), Decimal(100), Decimal(".03")) == Decimal(".09")


@pytest.mark.parametrize(("notional", "overrun"), [("126", False), ("126.01", True)])
def test_query_proves_executed_notional(notional, overrun):
    claim = {
        "key": "p4-test",
        "symbol": "SOLUSDT",
        "side": "SELL",
        "exit": False,
        "qty": "1",
    }
    result = {
        "clientOrderId": "p4-test",
        "orderId": 123,
        "updateTime": 1795953600000,
        "symbol": "SOLUSDT",
        "side": "SELL",
        "reduceOnly": False,
        "origQty": "1",
        "executedQty": "1",
        "avgPrice": notional,
        "cumQuote": notional,
        "positionSide": "BOTH",
        "status": "FILLED",
    }
    outcome = terminal_evidence(claim, result)
    assert outcome["overrun"] is overrun
    assert status({"outcome:p4-test": outcome})["fill_overruns"] == (
        {"p4-test": notional} if overrun else {}
    )
    with pytest.raises(ReadinessError, match="order_evidence_mismatch"):
        terminal_evidence(claim, {**result, "clientOrderId": "foreign"})


@pytest.mark.asyncio
async def test_claim_precedes_post_and_uncertain_is_not_resent():
    calls = []
    client = AsyncMock()
    journal = AsyncMock()
    keys = set()

    async def append(key, kind, details):
        assert kind == "claim"
        assert key == f"claim:{details['key']}"
        calls.append("claim")
        if key in keys:
            return False
        keys.add(key)
        return True

    async def request(path, *, fields, confirm=False, **kwargs):
        if confirm:
            assert f"claim:{fields['newClientOrderId']}" in keys
            assert fields["reduceOnly"] == "true"
        calls.append("post" if confirm else "query")
        raise ReadinessError("unavailable")

    journal.append.side_effect = append
    client.request.side_effect = request
    for _ in range(2):
        await send(
            client,
            journal,
            "fingerprint",
            symbol="SOLUSDT",
            side="BUY",
            qty=Decimal(1),
            signal="exit-signal",
            exit_order=True,
        )
    assert calls == ["claim", "post", "query", "claim"]
