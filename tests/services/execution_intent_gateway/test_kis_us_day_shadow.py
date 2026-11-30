"""hk 7456 shadow invariants on the E1 transport and decision boundary."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.models.kis_us_day_shadow import KisUsDayShadowChild
from app.schemas.execution_intent import (
    ExecutionIntentV4,
    KisUsDayMandate,
    KisUsDaySubmitChild,
    parse_child_request,
)
from app.services.execution_intent_gateway.gateway import GatewayOutcome
from app.services.execution_intent_gateway.kis_us_day_shadow import _submit_reason
from app.services.execution_intent_gateway.kis_us_day_shadow_forwarder import (
    shadow_submit,
)
from app.services.kis_us_daymarket_pilot.session import DayMarketWindow
from tests.services.execution_intent_gateway.test_http_route import (  # noqa: F401
    Harness,
    _route_on,
)

NOW = datetime(2026, 11, 30, 3, tzinfo=UTC)
WINDOW = DayMarketWindow(NOW - timedelta(hours=1), NOW + timedelta(hours=1))


def contracts(
    sleeve_id: int = 7,
) -> tuple[ExecutionIntentV4, KisUsDayMandate, KisUsDaySubmitChild]:
    mandate = KisUsDayMandate(
        mandate_id=uuid4(),
        account="kis_live_us_day",
        execution_mode="shadow",
        strategy="day-breakout",
        sleeve_id=sleeve_id,
        allowed_symbols=("BRK.B",),
        budget_usd_cents=30_000,
        price_band_bps=100,
        expires_at=NOW + timedelta(hours=2),
    )
    intent = ExecutionIntentV4(
        schema_version=4,
        intent_id=uuid4(),
        account="kis_live_us_day",
        venue="kis_us_day",
        execution_mode="shadow",
        mandate_id=mandate.mandate_id,
        sleeve_id=sleeve_id,
        strategy=mandate.strategy,
        symbol="BRK.B",
        side="buy",
        max_quantity=2,
        max_notional_usd_cents=20_000,
        limit_price_usd_cents=10_000,
        expires_at=NOW + timedelta(minutes=30),
        decision_ref="decision/42",
    )
    child = KisUsDaySubmitChild(
        action="submit",
        intent_id=intent.intent_id,
        idempotency_key=f"day-{uuid4()}",
        quantity=1,
        limit_price_usd_cents=10_000,
    )
    return intent, mandate, child


def test_i1_schema_and_mandate_can_only_be_shadow() -> None:
    intent, mandate, _ = contracts()
    for terms in (intent, mandate):
        with pytest.raises(ValidationError):
            type(terms).model_validate({**terms.model_dump(), "execution_mode": "live"})


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("account", "kis_live_us_day"),
        ("quantity", 1.5),
        ("limit_price_usd_cents", "10000"),
        ("action", "amend"),
        ("action", "cancel"),
    ],
)
def test_i2_child_shape(field: str, value: object) -> None:
    _, _, child = contracts()
    with pytest.raises(ValidationError):
        parse_child_request({**child.model_dump(mode="json"), field: value})


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("symbol", "NVDA", "mandate_scope_mismatch"),
        ("sleeve_id", 12, "mandate_scope_mismatch"),
        ("max_notional_usd_cents", 30_001, "notional_cap_exceeded"),
        ("expires_at", NOW, "authorization_expired"),
    ],
)
def test_i3_mandate_binding(field: str, value: object, reason: str) -> None:
    intent, mandate, child = contracts()
    changed = intent.model_copy(update={field: value})
    assert _submit_reason(changed, mandate, child, [], WINDOW, NOW) == reason


@pytest.mark.parametrize("price", [9_899, 10_001])
def test_i4_price_band_and_buy_ceiling(price: int) -> None:
    intent, mandate, child = contracts()
    changed = child.model_copy(update={"limit_price_usd_cents": price})
    assert (
        _submit_reason(intent, mandate, changed, [], WINDOW, NOW)
        == "price_outside_bound"
    )


def test_i5_missing_or_closed_calendar_refuses() -> None:
    intent, mandate, child = contracts()
    assert _submit_reason(intent, mandate, child, [], None, NOW) == "day_market_closed"
    cutoff = DayMarketWindow(WINDOW.opens, NOW)
    assert (
        _submit_reason(intent, mandate, child, [], cutoff, NOW) == "day_market_closed"
    )


def test_i6_shadow_forwarder_only_returns_simulation() -> None:
    intent, _, child = contracts()
    assert shadow_submit(intent, child) == {
        "shadow": True,
        "sent": False,
        "symbol": "BRK.B",
        "side": "buy",
        "quantity": 1,
        "limit_price_usd_cents": 10_000,
    }


def test_i7_budget_counts_across_intents_and_quantity_within_intent() -> None:
    intent, mandate, child = contracts()
    two_shares = child.model_copy(update={"quantity": 2})
    prior = KisUsDayShadowChild(
        intent_id=intent.intent_id, result=shadow_submit(intent, two_shares)
    )
    assert (
        _submit_reason(intent, mandate, child, [prior], WINDOW, NOW)
        == "quantity_cap_exceeded"
    )
    other = intent.model_copy(update={"intent_id": uuid4()})
    assert (
        _submit_reason(other, mandate, two_shares, [prior], WINDOW, NOW)
        == "notional_cap_exceeded"
    )


def test_i8_http_confirmation_and_live_flag_are_independent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    intent, _, child = contracts()
    h = Harness()
    calls = []

    class ShadowPath:
        async def handle(self, request: KisUsDaySubmitChild) -> GatewayOutcome:
            calls.append(request)
            return GatewayOutcome(
                status="shadowed", result=shadow_submit(intent, request)
            )

    monkeypatch.setattr(h.gateway, "_kis_us_day_shadow", ShadowPath())
    monkeypatch.setenv("EXECUTION_INTENT_GATEWAY_KIS_US_DAY_LIVE_ENABLED", "true")
    body = child.model_dump(mode="json")
    assert h.post(body, confirm=None).json()["reason"] == "confirm_required"
    assert calls == []
    response = h.post(body)
    assert response.status_code == 200
    assert response.json()["status"] == "shadowed"
    assert response.json()["result"]["sent"] is False
    assert response.json()["broker_order_id"] is None
    assert calls == [child]
    assert h.broker.calls == []
