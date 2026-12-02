"""hk 7514 — the pure send-field report behind the mock order previews."""

from __future__ import annotations

import pytest

from app.services.mock_send_fields import (
    MISSING_SEND_FIELDS_KEY,
    attach_missing_send_fields,
    missing_send_fields,
    strategy_reason,
)

pytestmark = pytest.mark.unit


def test_absent_strategy_is_attribution_required():
    assert strategy_reason(None) == "attribution_required"


@pytest.mark.parametrize("value", ["", "   ", "none", "NULL"])
def test_blank_or_placeholder_strategy_is_placeholder_strategy(value):
    assert strategy_reason(value) == "placeholder_strategy"


def test_usable_strategy_has_no_reason():
    assert strategy_reason("unit-test") is None


def test_complete_call_lists_no_missing_fields():
    assert missing_send_fields(strategy="unit-test", confirm=True) == []


def test_missing_strategy_and_confirm_are_listed_in_send_order():
    assert missing_send_fields(strategy=None, confirm=False) == [
        {"field": "strategy", "reason": "attribution_required"},
        {"field": "confirm", "reason": "confirm_required"},
    ]


def test_confirm_must_be_exactly_true_not_merely_truthy():
    assert missing_send_fields(strategy="unit-test", confirm=1) == [
        {"field": "confirm", "reason": "confirm_required"},
    ]


def test_attach_adds_the_key_in_place_and_returns_the_same_dict():
    response = {"success": True}
    returned = attach_missing_send_fields(response, strategy="", confirm=False)
    assert returned is response
    assert response[MISSING_SEND_FIELDS_KEY] == [
        {"field": "strategy", "reason": "placeholder_strategy"},
        {"field": "confirm", "reason": "confirm_required"},
    ]
