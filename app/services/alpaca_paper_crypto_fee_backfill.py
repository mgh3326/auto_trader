"""Manual backfill of Alpaca paper crypto fees into the order ledger (hk 6890).

Broker access is the activity feeds only (GET). Ledger writes go through
``AlpacaPaperLedgerService``; an order that cannot be proven gets a closed
reason and the pass goes on to the next one.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any

from app.services.alpaca_paper_crypto_fee_evidence import (
    REASON_COVERAGE,
    REASON_FILL_SET,
    REASON_UNATTRIBUTABLE,
    FeeLeg,
    FeeMatch,
    exact_decimal,
    match_crypto_fee,
)
from app.services.alpaca_paper_crypto_fee_feeds import (
    MAX_PAGES,
    read_crypto_fee_feeds,
)

_BATCH = 100


@dataclass(frozen=True)
class _Order:
    """Plain values: a commit or rollback must not expire what we still read."""

    ledger_id: int
    client_order_id: str
    broker_order_id: str | None
    symbol: str
    side: str
    filled_qty: Decimal
    opened_on: date


def _snapshot(row: Any) -> _Order:
    return _Order(
        ledger_id=row.id,
        client_order_id=row.client_order_id,
        broker_order_id=row.broker_order_id,
        symbol=row.execution_symbol,
        side=row.side,
        filled_qty=exact_decimal(row.filled_qty) or Decimal("0"),
        # The earlier of the two: the claim precedes the send, so no fill of
        # this order is older, even when the submit was recorded much later.
        opened_on=min(t for t in (row.created_at, row.submitted_at) if t is not None)
        .astimezone(UTC)
        .date(),
    )


class AlpacaPaperCryptoFeeBackfill:
    def __init__(self, ledger: Any, broker: Any) -> None:
        self._ledger = ledger
        self._broker = broker

    async def run(
        self,
        *,
        commit: bool = False,
        client_order_id: str | None = None,
        today: date | None = None,
        batch_size: int = _BATCH,
        max_pages: int = MAX_PAGES,
    ) -> dict[str, Any]:
        """One pass over every unbooked order; preview unless ``commit``."""
        today = today or datetime.now(UTC).date()
        orders = await self._candidates(client_order_id, batch_size)
        items: list[dict[str, Any]] = []
        if orders:
            requested_since = min(order.opened_on for order in orders) - timedelta(
                days=1
            )
            # A feed failure raises here, before any write.
            feeds = await read_crypto_fee_feeds(
                self._broker,
                since=requested_since,
                max_pages=max_pages,
            )
            shared = Counter(order.broker_order_id for order in orders)
            for order in orders:
                item: dict[str, Any] = {
                    "ledger_id": order.ledger_id,
                    "client_order_id": order.client_order_id,
                    "symbol": order.symbol,
                    "side": order.side,
                }
                try:
                    if order.broker_order_id and shared[order.broker_order_id] > 1:
                        match = FeeMatch(reason=REASON_UNATTRIBUTABLE)
                    else:
                        match = match_crypto_fee(
                            FeeLeg(
                                order.broker_order_id,
                                order.symbol,
                                order.side,
                                order.filled_qty,
                            ),
                            fills=feeds.fills,
                            activities=feeds.activities,
                            read_since=feeds.since,
                            today=today,
                        )
                        if (
                            feeds.since > requested_since
                            and order.opened_on < feeds.since
                            and match.reason == REASON_FILL_SET
                        ):
                            match = FeeMatch(reason=REASON_COVERAGE)
                    item.update(_describe(match))
                    if commit:
                        item["write"] = await self._write(order, match)
                except Exception as exc:  # one order never stops the pass
                    item.update(write="failed", error_class=type(exc).__name__)
                    if commit:
                        await self._ledger.session.rollback()
                items.append(item)
        return {"dry_run": not commit, "count": len(items), "items": items}

    async def _candidates(
        self, client_order_id: str | None, batch_size: int
    ) -> list[_Order]:
        orders: list[_Order] = []
        after_id = 0
        while True:
            rows = await self._ledger.list_crypto_fee_candidates(
                after_id=after_id, limit=batch_size, client_order_id=client_order_id
            )
            orders += [_snapshot(row) for row in rows]
            if len(rows) < batch_size:
                return orders
            after_id = orders[-1].ledger_id

    async def _write(self, order: _Order, match: FeeMatch) -> str:
        if match.booked:
            return await self._ledger.record_crypto_fee(
                order.ledger_id,
                broker_order_id=order.broker_order_id,
                filled_qty=order.filled_qty,
                fee_amount=match.amount,
                fee_currency=match.currency,
                net_received_qty=match.net_received_qty,
            )
        return await self._ledger.record_crypto_fee_pending(
            order.ledger_id,
            broker_order_id=order.broker_order_id,
            filled_qty=order.filled_qty,
            reason=match.reason,
        )


def _describe(match: FeeMatch) -> dict[str, Any]:
    def text(value: Decimal | None) -> str | None:
        return None if value is None else format(value, "f")

    return {
        "fee_amount": text(match.amount),
        "fee_currency": match.currency,
        "net_received_qty": text(match.net_received_qty),
        "reason": match.reason,
    }
