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
    assert _explicit_filled_qty({"execution": {"filledQuantity": "0"}}) == 0
    assert _explicit_filled_qty({"execution": {"filledQuantity": 0}}) == 0
    assert _explicit_filled_qty({"execution": {"filledQuantity": "3"}}) == 3


@pytest.mark.parametrize(
    "raw",
    [
        None,
        {},
        {"execution": None},
        {"execution": {}},
        {"execution": {"filledQuantity": None}},
        {"execution": {"filledQuantity": ""}},
        {"execution": {"filledQuantity": "abc"}},
        {"execution": {"filledQuantity": "-1"}},
        {"execution": {"filledQuantity": "1.5"}},
        {"execution": {"filledQuantity": True}},
        {"execution": {"filledQuantity": float("nan")}},
        {"filledQuantity": "3"},
    ],
)
def test_an_unreadable_or_missing_quantity_is_unknown(raw: object) -> None:
    assert _explicit_filled_qty(raw) is None
