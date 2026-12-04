"""hk 8354 — which Toss live order detail counts as settled.

The reconcile kernel stores the broker's terminal order snapshot in ``raw_response``
and leaves ``filled_qty`` NULL on its no-fill branch. A terminal zero-fill cancel or
rejection therefore has its quantity only in that snapshot; an order with neither is
unknown and is never settled.
"""

from __future__ import annotations

import pytest

from app.services.execution_intent_gateway.toss_live_final_fill import (
    _explicit_filled_qty,
)

pytestmark = pytest.mark.unit


def test_the_brokers_explicit_zero_is_a_value() -> None:
    def raw(qty: object, order: str = "T1") -> dict:
        return {"orderId": order, "execution": {"filledQuantity": qty}}

    assert _explicit_filled_qty(raw("0"), order_id="T1") == 0
    assert _explicit_filled_qty(raw(0), order_id="T1") == 0
    assert _explicit_filled_qty(raw("3"), order_id="T1") == 3


@pytest.mark.parametrize(
    "snapshot",
    [
        {"execution": {"filledQuantity": "0"}},  # no order id at all
        {"orderId": "", "execution": {"filledQuantity": "0"}},
        {"orderId": "OTHER", "execution": {"filledQuantity": "0"}},
        {"orderId": 7, "execution": {"filledQuantity": "0"}},
    ],
)
def test_a_snapshot_of_another_order_proves_nothing(snapshot: dict) -> None:
    assert _explicit_filled_qty(snapshot, order_id="T1") is None


def test_the_settlement_requires_the_broker_snapshot_quantity() -> None:
    """The booked column alone is the kernel's rounded delta, not the evidence."""
    import inspect

    from app.services.execution_intent_gateway import toss_live_final_fill as module

    source = inspect.getsource(module._terminal_rows)
    # The explicit snapshot read decides the quantity; the booked column only has
    # to agree with it.
    assert "quantity = _explicit_filled_qty(" in source
    assert source.index("quantity = _explicit_filled_qty") < source.index(
        "row.filled_qty is not None"
    )


@pytest.mark.parametrize(
    "raw",
    [
        None,
        {},
        {"orderId": "T1", "execution": None},
        {"orderId": "T1", "execution": {}},
        {"orderId": "T1", "execution": {"filledQuantity": None}},
        {"orderId": "T1", "execution": {"filledQuantity": ""}},
        {"orderId": "T1", "execution": {"filledQuantity": "abc"}},
        {"orderId": "T1", "execution": {"filledQuantity": "-1"}},
        {"orderId": "T1", "execution": {"filledQuantity": "1.5"}},
        {"orderId": "T1", "execution": {"filledQuantity": True}},
        {"orderId": "T1", "execution": {"filledQuantity": float("nan")}},
        {"orderId": "T1", "filledQuantity": "3"},
    ],
)
def test_an_unreadable_or_missing_quantity_is_unknown(raw: object) -> None:
    assert _explicit_filled_qty(raw, order_id="T1") is None
