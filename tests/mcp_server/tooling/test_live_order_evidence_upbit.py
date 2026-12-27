from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest


def _detail(**kw):
    base = {
        "uuid": "U-1",
        "state": "wait",
        "executed_volume": "0",
        "remaining_volume": "1",
        "avg_price": None,
        "price": "100",
    }
    base.update(kw)
    return base


@pytest.mark.unit
@pytest.mark.asyncio
async def test_upbit_adapter_wait_is_pending():
    from app.mcp_server.tooling import live_order_evidence as ev
    from app.services.brokers.kis.mock_scalping_exec.fill_evidence import FillVerdict

    class _Row:
        order_no = "U-1"

    with patch.object(ev, "fetch_order_detail", new=AsyncMock(return_value=_detail())):
        e = await ev.UpbitEvidenceAdapter().fetch_evidence(_Row())
    assert e.verdict == FillVerdict.PENDING


@pytest.mark.unit
@pytest.mark.asyncio
async def test_upbit_adapter_done_filled():
    from app.mcp_server.tooling import live_order_evidence as ev
    from app.services.brokers.kis.mock_scalping_exec.fill_evidence import FillVerdict

    class _Row:
        order_no = "U-1"

    detail = _detail(
        state="done", executed_volume="1", remaining_volume="0", avg_price="101.5"
    )
    with patch.object(ev, "fetch_order_detail", new=AsyncMock(return_value=detail)):
        e = await ev.UpbitEvidenceAdapter().fetch_evidence(_Row())
    assert e.verdict == FillVerdict.FILLED
    assert e.filled_qty == Decimal("1")
    assert e.avg_price == Decimal("101.5")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_upbit_adapter_partial():
    from app.mcp_server.tooling import live_order_evidence as ev
    from app.services.brokers.kis.mock_scalping_exec.fill_evidence import FillVerdict

    class _Row:
        order_no = "U-1"

    detail = _detail(
        state="wait", executed_volume="0.4", remaining_volume="0.6", avg_price="100"
    )
    with patch.object(ev, "fetch_order_detail", new=AsyncMock(return_value=detail)):
        e = await ev.UpbitEvidenceAdapter().fetch_evidence(_Row())
    assert e.verdict == FillVerdict.PARTIAL
    assert e.filled_qty == Decimal("0.4")


@pytest.mark.unit
@pytest.mark.asyncio
async def test_upbit_adapter_cancelled_zero_fill_is_cancelled():
    from app.mcp_server.tooling import live_order_evidence as ev
    from app.services.brokers.kis.mock_scalping_exec.fill_evidence import FillVerdict

    class _Row:
        order_no = "U-1"

    detail = _detail(
        state="cancel", executed_volume="0", remaining_volume="0", avg_price=None
    )
    with patch.object(ev, "fetch_order_detail", new=AsyncMock(return_value=detail)):
        e = await ev.UpbitEvidenceAdapter().fetch_evidence(_Row())
    assert e.verdict == FillVerdict.CANCELLED


@pytest.mark.unit
@pytest.mark.asyncio
async def test_upbit_adapter_unknown_state_is_fail_closed_none():
    from app.mcp_server.tooling import live_order_evidence as ev
    from app.services.brokers.kis.mock_scalping_exec.fill_evidence import FillVerdict

    class _Row:
        order_no = "U-UNKNOWN"

    detail = _detail(
        state="unknown", executed_volume="0", remaining_volume="0", avg_price=None
    )
    with patch.object(ev, "fetch_order_detail", new=AsyncMock(return_value=detail)):
        e = await ev.UpbitEvidenceAdapter().fetch_evidence(_Row())
    assert e.verdict == FillVerdict.NONE
    assert e.reason_code == "unexpected_order_state"


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state,executed,remaining,verdict,cancelled",
    [
        ("wait", "0.4", "0.6", "partial", False),
        ("cancel", "0.4", "0.6", "partial", True),
        ("done", "0.4", "0.6", "partial", False),
        ("done", "1", "0", "filled", False),
        ("done", "1", None, "filled", False),
        ("cancel", "1", "0", "filled", True),
        ("cancel", "1", None, "filled", True),
        ("cancel", "0", "1", "cancelled", False),
    ],
)
async def test_upbit_adapter_reads_the_cancel_state(
    state, executed, remaining, verdict, cancelled
):
    from app.mcp_server.tooling import live_order_evidence as ev

    class _Row:
        order_no = "U-1"

    detail = _detail(
        state=state,
        executed_volume=executed,
        remaining_volume=remaining,
        avg_price="100",
    )
    if remaining is None:
        del detail["remaining_volume"]
    with patch.object(ev, "fetch_order_detail", new=AsyncMock(return_value=detail)):
        e = await ev.UpbitEvidenceAdapter().fetch_evidence(_Row())
    assert (e.verdict.value, e.order_cancelled) == (verdict, cancelled)


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "paid_fee,expected",
    [
        ("12.50000001", Decimal("12.50000001")),
        ("0", None),
        (None, None),
        ("", None),
        ("-1", None),
        ("abc", None),
        ("NaN", None),
        ("Infinity", None),
    ],
)
async def test_upbit_adapter_paid_fee(paid_fee, expected):
    from app.mcp_server.tooling import live_order_evidence as ev

    class _Row:
        order_no = "U-1"

    detail = _detail(
        state="cancel",
        executed_volume="0.4",
        remaining_volume="0.6",
        avg_price="100",
    )
    if paid_fee is not None:
        detail["paid_fee"] = paid_fee
    with patch.object(ev, "fetch_order_detail", new=AsyncMock(return_value=detail)):
        e = await ev.UpbitEvidenceAdapter().fetch_evidence(_Row())
    assert e.paid_fee == expected
