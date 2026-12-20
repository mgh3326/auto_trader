"""KIS live adapter for the P6 US day-market pilot.

Reads go through the existing live ``KISClient``; the day-market POSTs go
through ``OverseasDaytimeClient`` on that same client (no host change). Order
evidence comes from the existing overseas daily-order inquiry (TTTS3035R) and
is read for one exchange; a failed read is an unknown, never "not found".
Accepted orders are recorded in ``review.live_order_ledger`` through its
service-layer writer; fills are booked there only by the existing
evidence-first ``live_reconcile_orders`` path.
"""

import hashlib
import hmac
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Literal, Protocol

from app.core.symbol import to_db_symbol
from app.services.brokers.kis.overseas_daytime import (
    DaytimeBook,
    DaytimeSendResult,
    OverseasDaytimeClient,
    daytime_limit_price,
)
from app.services.brokers.kis.send_outcome import (
    OrderSendDisposition,
    OrderSendOutcomeTracker,
)
from app.services.kis_us_daymarket_pilot.limits import EXCHANGES
from app.services.kis_us_daymarket_pilot.session import KST

logger = logging.getLogger(__name__)

STRATEGY = "kis_us_daymarket_pilot_p6"
US_NATION_NAMES = frozenset({"미국", "US", "USA"})
BeforeSend = Callable[[], Awaitable[None]]


class ExitCheckUnavailable(RuntimeError):
    def __init__(self, reason: str, error: Exception) -> None:
        super().__init__(reason)
        self.reason = reason
        self.error_type = type(error).__name__


@dataclass(frozen=True, slots=True)
class SendAttempt:
    status: Literal["accepted", "rejected", "unknown"]
    result: DaytimeSendResult | None
    error_type: str | None = None


@dataclass(frozen=True, slots=True)
class OrderState:
    status: str  # pending | partial | partial_fill | filled | cancelled | expired | rejected | ...
    filled_qty: int
    remaining_qty: int
    fill_price: Decimal | None
    row: dict[str, Any]


class PilotBroker(Protocol):
    def account_reference(self) -> str: ...

    async def exchange(self, symbol: str) -> str: ...

    async def book(self, symbol: str, exchange: str) -> DaytimeBook: ...

    async def submit(
        self,
        *,
        side: Literal["buy", "sell"],
        symbol: str,
        exchange: str,
        price: Decimal,
        quantity: int,
        before_send: BeforeSend,
    ) -> SendAttempt: ...

    async def cancel(
        self,
        *,
        order_no: str,
        symbol: str,
        exchange: str,
        quantity: int,
        before_send: BeforeSend,
    ) -> SendAttempt: ...

    async def order_state(
        self,
        *,
        order_no: str,
        symbol: str,
        branch_no: str | None = None,
        claimed_at: datetime,
        side: Literal["buy", "sell"],
        quantity: int,
        price: Decimal,
    ) -> OrderState | None: ...

    async def average_price(self, symbol: str) -> Decimal | None: ...

    async def held_quantity(self, symbol: str) -> Decimal: ...

    async def usd_orderable(self) -> Decimal | None: ...

    async def record_ledger(
        self,
        *,
        signal_id: str,
        side: Literal["buy", "sell"],
        symbol: str,
        exchange: str,
        price: Decimal,
        quantity: int,
        result: DaytimeSendResult,
    ) -> int | None: ...


def account_reference(app_secret: str, account_no: str) -> str:
    return hmac.new(
        app_secret.encode(),
        f"kis_us_daymarket_p6:{account_no}".encode(),
        hashlib.sha256,
    ).hexdigest()


def _decimal(value: Any) -> Decimal | None:
    try:
        parsed = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def order_state_from_row(row: dict[str, Any]) -> OrderState:
    from app.mcp_server.tooling.orders_modify_cancel import (
        _normalize_kis_overseas_order,
    )

    normalized = _normalize_kis_overseas_order(row)
    filled = int(normalized["filled_qty"])
    price = _decimal(normalized["filled_avg_price"]) if filled > 0 else None
    return OrderState(
        status=str(normalized["status"]),
        filled_qty=filled,
        remaining_qty=int(normalized["remaining_qty"]),
        fill_price=price if price is not None and price > 0 else None,
        row=dict(row),
    )


def _field(row: dict, name: str) -> str:
    value = row.get(name, row.get(name.upper()))
    return "" if value is None else str(value).strip()


def _terminal_state(
    row: dict,
    side: Literal["buy", "sell"],
    quantity: int,
    price: Decimal,
    *,
    complete_history: bool,
) -> OrderState | None:
    filled = _decimal(_field(row, "ft_ccld_qty"))
    remaining = _decimal(_field(row, "nccs_qty"))
    if (
        filled is None
        or remaining is None
        or filled < 0
        or filled > quantity
        or filled != filled.to_integral_value()
        or remaining != 0
    ):
        return None

    from app.mcp_server.tooling.orders_modify_cancel import (
        _map_kis_status,
        row_has_cancel_evidence,
    )

    status = _map_kis_status(
        quantity,
        int(filled),
        0,
        _field(row, "prcs_stat_name"),
        cancel_evidence=row_has_cancel_evidence(row),
    )
    rejected = any(
        _field(row, name).strip("0-") for name in ("rjct_rson", "rjct_rson_name")
    )
    if status == "filled" and filled == quantity and not rejected:
        fill_price = _decimal(_field(row, "ft_ccld_unpr3"))
        if fill_price is None or fill_price <= 0:
            return None
        if (side == "buy" and fill_price > price) or (
            side == "sell" and fill_price < price
        ):
            return None
        return OrderState(status, quantity, 0, fill_price, dict(row))
    if 0 < filled < quantity and not rejected:
        # Numeric remaining=0 proves no open remainder even when the status
        # name is stale (접수/미체결). Never book a partial fill as a full fill;
        # the caller alerts and stays unresolved.
        return OrderState("partial_fill", int(filled), 0, None, dict(row))
    # Preserve the existing expiry rule for complete inquiries. A partial
    # inquiry needs affirmative cancellation or rejection evidence.
    if filled == 0 and (
        rejected or status == "cancelled" or (complete_history and status == "expired")
    ):
        fill_price = _field(row, "ft_ccld_unpr3")
        if fill_price and _decimal(fill_price) != 0:
            return None
        return OrderState("rejected" if rejected else status, 0, 0, None, dict(row))
    return None


class KisDaymarketBroker:
    def __init__(self, client: Any | None = None) -> None:
        if client is None:
            from app.services.brokers.kis import KISClient

            client = KISClient()
        if getattr(client, "_is_mock_client", False):
            raise PermissionError("P6 runs on the live KIS client only")
        self._client = client
        self._daytime = OverseasDaytimeClient(client)

    def account_reference(self) -> str:
        settings = self._client._settings
        account = str(settings.kis_account_no or "").strip()
        if not account:
            raise PermissionError("KIS account number is not configured")
        return account_reference(settings.kis_app_secret, account)

    async def exchange(self, symbol: str) -> str:
        from app.services.us_symbol_universe_service import get_us_exchange_by_symbol

        exchange = str(await get_us_exchange_by_symbol(symbol)).strip().upper()
        if exchange not in EXCHANGES:
            raise PermissionError("symbol is not on a supported US exchange")
        return exchange

    async def book(self, symbol: str, exchange: str) -> DaytimeBook:
        return await self._daytime.asking_price(symbol=symbol, exchange_code=exchange)

    async def submit(
        self,
        *,
        side: Literal["buy", "sell"],
        symbol: str,
        exchange: str,
        price: Decimal,
        quantity: int,
        before_send: BeforeSend,
    ) -> SendAttempt:
        if type(quantity) is not int or quantity < 1:
            raise ValueError("P6 order quantity must be a positive whole share count")
        from app.services.protected_quantity_service import (
            ProtectionStateUnavailable,
            prepare_live_sell_lease,
            release_live_sell_lease_preserving_outcome,
        )

        lease = None
        if side == "sell":
            # The existing protected-quantity floor (G1) holds across the send.
            try:
                lease = await prepare_live_sell_lease(
                    account_scope="kis_live", market="us", symbol=symbol
                )
            except ProtectionStateUnavailable:
                return SendAttempt("rejected", None, "ProtectionStateUnavailable")
        attempt: SendAttempt | None = None
        try:
            if lease is not None and lease.active:
                try:
                    holdings = await _holdings(symbol)
                except Exception as exc:
                    raise ExitCheckUnavailable("exit_holdings_unreadable", exc) from exc
                try:
                    decision = await lease.evaluate(
                        quantity=quantity,
                        kind="new",
                        fresh_broker_sellable=None
                        if holdings is None
                        else holdings.get("broker_sellable_quantity"),
                        fresh_broker_held=None
                        if holdings is None
                        else holdings.get("total_quantity"),
                        sellable_observed=holdings is not None
                        and holdings.get("sellable_observed") is True,
                    )
                except Exception as exc:
                    raise ExitCheckUnavailable("exit_lease_unreadable", exc) from exc
                if not decision.allowed:
                    return SendAttempt("rejected", None, "ProtectedQuantityFloor")
            hook_error: Exception | None = None

            async def run_hook() -> None:
                nonlocal hook_error
                try:
                    await before_send()
                except Exception as exc:
                    hook_error = exc
                    raise

            outcome = OrderSendOutcomeTracker()
            try:
                result = await self._daytime.place_limit(
                    side=side,
                    symbol=symbol,
                    exchange_code=exchange,
                    quantity=quantity,
                    price=price,
                    pre_send_hook=run_hook,
                    outcome=outcome,
                )
            except Exception as exc:  # noqa: BLE001 - classified by the boundary
                if hook_error is exc:
                    raise
                if hook_error is not None:
                    raise hook_error from exc
                attempt = _attempt_from_exception(outcome, exc)
            else:
                attempt = SendAttempt(result.status, result)
            return attempt
        finally:
            # A verified cleanup error after the broker answered must not
            # replace the established send result (same helper as G1 sells).
            await release_live_sell_lease_preserving_outcome(
                lease,
                operation="kis_us_daymarket_p6_sell",
                broker_response_observed=attempt is not None,
            )

    async def cancel(
        self,
        *,
        order_no: str,
        symbol: str,
        exchange: str,
        quantity: int,
        before_send: BeforeSend,
    ) -> SendAttempt:
        outcome = OrderSendOutcomeTracker()
        try:
            result = await self._daytime.cancel(
                order_no=order_no,
                symbol=symbol,
                exchange_code=exchange,
                quantity=quantity,
                pre_send_hook=before_send,
                outcome=outcome,
            )
        except Exception as exc:  # noqa: BLE001 - classified by the send boundary
            return _attempt_from_exception(outcome, exc)
        return SendAttempt(result.status, result)

    async def order_state(
        self,
        *,
        order_no: str,
        symbol: str,
        branch_no: str | None = None,
        claimed_at: datetime,
        side: Literal["buy", "sell"],
        quantity: int,
        price: Decimal,
    ) -> OrderState | None:
        # The P6 daytime window belongs to the next US trading day after the
        # 20:00 ET rollover, which is already the claim's KST calendar date.
        business_date = claimed_at.astimezone(KST).strftime("%Y%m%d")
        price = daytime_limit_price(price)
        branch_no = (branch_no or "").strip()

        def matching_row(rows: list[dict]) -> dict | None:
            matches_by_row: dict[tuple[tuple[str, str], ...], dict] = {}
            for row in rows:
                if _field(row, "odno").lstrip("0") == order_no.lstrip("0") and (
                    not branch_no or _field(row, "ord_gno_brno") == branch_no
                ):
                    normalized = tuple(
                        sorted((str(key), str(value)) for key, value in row.items())
                    )
                    matches_by_row.setdefault(normalized, row)
            matches = list(matches_by_row.values())
            if len(matches) > 1:
                raise RuntimeError("order number matches more than one history row")
            if not matches or not order_no.lstrip("0"):
                return None
            row = matches[0]
            if (
                to_db_symbol(_field(row, "pdno")) != to_db_symbol(symbol)
                or _field(row, "ord_dt") != business_date
                or _field(row, "sll_buy_dvsn_cd") != {"buy": "02", "sell": "01"}[side]
                or _decimal(_field(row, "ft_ord_qty")) != quantity
                or _decimal(_field(row, "ft_ord_unpr3")) != price
            ):
                return None
            return row

        def terminal_match(rows: list[dict]) -> dict | None:
            if not branch_no:
                return None
            row = matching_row(rows)
            return (
                row
                if row is not None
                and _terminal_state(row, side, quantity, price, complete_history=False)
                else None
            )

        rows = await self._client.inquire_daily_order_overseas(
            start_date=business_date,
            end_date=business_date,
            symbol=symbol,
            # TTTS3035R uses NASD for the complete US market. BAQ/BAY/BAA
            # are daytime quote exchange codes.
            exchange_code="NASD",
            first_page_terminal_match=terminal_match,
        )
        row = matching_row(rows)
        if row is None:
            return None
        terminal = _terminal_state(row, side, quantity, price, complete_history=True)
        if terminal is not None:
            return terminal
        state = order_state_from_row(row)
        return state if state.status in {"pending", "partial"} else None

    async def average_price(self, symbol: str) -> Decimal | None:
        holdings = await _holdings(symbol)
        if holdings is None:
            return None
        price = _decimal(holdings.get("avg_price"))
        return price if price is not None and price > 0 else None

    async def held_quantity(self, symbol: str) -> Decimal:
        """Account-wide held quantity; a failed read raises (never zero)."""
        holdings = await _holdings(symbol)
        if holdings is None:
            return Decimal(0)
        quantity = _decimal(holdings.get("total_quantity"))
        if quantity is None or quantity < 0:
            raise RuntimeError("holdings quantity is unreadable")
        return quantity

    async def usd_orderable(self) -> Decimal | None:
        """USD general orderable amount from the normalized US margin row.

        ``inquire_overseas_margin`` normalizes rows and turns a missing field
        into 0.0, so a non-positive value is unknown, never proven zero cash.
        ``frcr_gnrl_ord_psbl_amt`` is the field the rest of the repo reads
        (ROB-374); the field-1 amount can be 0 while buying power exists.
        """
        rows = await self._client.inquire_overseas_margin(is_mock=False)
        us_rows = [
            row
            for row in rows or []
            if str(row.get("crcy_cd") or "").strip().upper() == "USD"
            and str(row.get("natn_name") or "").strip() in US_NATION_NAMES
        ]
        if len(us_rows) != 1:
            return None
        value = _decimal(us_rows[0].get("frcr_gnrl_ord_psbl_amt"))
        return value if value is not None and value > 0 else None

    async def record_ledger(
        self,
        *,
        signal_id: str,
        side: Literal["buy", "sell"],
        symbol: str,
        exchange: str,
        price: Decimal,
        quantity: int,
        result: DaytimeSendResult,
    ) -> int | None:
        from app.mcp_server.tooling.live_order_ledger import _save_live_order_ledger
        from app.services.live_correlation import live_correlation_id

        correlation_id = live_correlation_id(
            account_scope="kis_live",
            symbol=symbol,
            side=side,
            price=price,
            quantity=Decimal(quantity),
            kst_trade_day=datetime.now(KST).strftime("%Y-%m-%d"),
            rung=signal_id,
        )
        return await _save_live_order_ledger(
            broker="kis",
            account_scope="kis_live",
            market="us",
            symbol=symbol,
            exchange=exchange,
            market_symbol=symbol,
            side=side,
            order_kind="limit",
            quantity=quantity,
            price=float(price),
            amount=float(price * quantity),
            currency="USD",
            order_no=result.order_no,
            order_time=result.order_time,
            status="accepted",
            response_code="0",
            response_message=result.message,
            raw_response=result.raw,
            reason="kis_us_daymarket_pilot_p6",
            thesis=None,
            strategy=STRATEGY,
            target_price=None,
            stop_loss=None,
            min_hold_days=None,
            notes=f"signal_id={signal_id}; session=us_day_market",
            exit_reason=None,
            indicators_snapshot=None,
            idempotency_key=signal_id,
            correlation_id=correlation_id,
        )


async def _holdings(symbol: str) -> dict[str, Any] | None:
    """The same live holdings read the order-validation guards use."""
    from app.mcp_server.tooling.order_validation import _get_holdings_for_order

    return await _get_holdings_for_order(symbol, "equity_us", is_mock=False)


def _attempt_from_exception(
    outcome: OrderSendOutcomeTracker, exc: BaseException
) -> SendAttempt:
    if outcome.disposition is OrderSendDisposition.NOT_CREATED:
        return SendAttempt("rejected", None, type(exc).__name__)
    return SendAttempt("unknown", None, type(exc).__name__)
