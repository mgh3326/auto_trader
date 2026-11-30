"""Produce a simulated result without an order identifier or a fill."""

from app.schemas.execution_intent import ExecutionIntentV4, KisUsDaySubmitChild


def shadow_submit(
    intent: ExecutionIntentV4, request: KisUsDaySubmitChild
) -> dict[str, bool | str | int]:
    return {
        "shadow": True,
        "sent": False,
        "symbol": intent.symbol,
        "side": intent.side,
        "quantity": request.quantity,
        "limit_price_usd_cents": request.limit_price_usd_cents,
    }
