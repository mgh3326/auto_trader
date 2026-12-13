"""Fenced placement of one Binance spot pilot order."""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from . import constants
from .client import ClientError, PreWireRefused, SendPermit, SpotClient, _kst_today
from .evidence import EvidenceError, _decimal
from .filters import FilterError, validate_filters
from .guards import Book, Order, Position, Refused, _number, check_order
from .journal import Journal, OrderClaim
from .operations import Confirmation, OperationRefused, PilotOperations, _claim
from .projection import ProjectionError, project


def _validate_claim(claim: OrderClaim) -> None:
    # Apply the same input contract even when called outside the HTTP router.
    if claim.symbol == "BNBUSDT":
        raise OperationRefused("bnb_fee_bound_unproven")
    if claim.origin == "board":
        if (
            claim.time_in_force != "GTC"
            or not isinstance(claim.rationale, str)
            or len(claim.rationale.strip()) < 10
            or claim.line_ref is not None
            or claim.line_price is not None
        ):
            raise OperationRefused("rationale_required")
    elif claim.origin == "fillwire":
        if claim.side != "SELL" or claim.time_in_force != "IOC":
            raise OperationRefused("fillwire_sell_only")
        if (
            not isinstance(claim.rationale, str)
            or not claim.rationale.strip()
            or not isinstance(claim.line_ref, str)
            or not claim.line_ref.strip()
            or claim.line_price is None
        ):
            raise OperationRefused("line_authority_required")
        _number(claim.line_price, positive=True)
    else:
        raise OperationRefused("order_shape_invalid")
    _number(claim.price, positive=True)
    _number(claim.quantity, positive=True)


def _matches(row: Mapping[str, Any], claim: OrderClaim) -> bool:
    return (
        row.get("kind") == "claim"
        and row.get("event_key") == claim.key
        and row.get("symbol") == claim.symbol
        and row.get("side") == claim.side
        and row.get("origin") == claim.origin
        and row.get("time_in_force") == claim.time_in_force
        and row.get("limit_price") == claim.price
        and row.get("quantity") == claim.quantity
        and row.get("rationale") == claim.rationale
        and row.get("line_ref") == claim.line_ref
        and row.get("line_price") == claim.line_price
    )


def _ack_matches(response: object, claim: OrderClaim) -> bool:
    try:
        return (
            isinstance(response, Mapping)
            and response.get("symbol") == claim.symbol
            and response.get("clientOrderId") == claim.key
            and type(response.get("orderId")) is int
            and response["orderId"] >= 0
            and response.get("side") == claim.side
            and response.get("type") == "LIMIT"
            and response.get("timeInForce") == claim.time_in_force
            and _decimal(response.get("price"), positive=True) == claim.price
            and _decimal(response.get("origQty"), positive=True) == claim.quantity
            and response.get("status")
            in {"NEW", "PARTIALLY_FILLED", "FILLED", "EXPIRED", "EXPIRED_IN_MATCH"}
        )
    except EvidenceError:
        return False


class Admission:
    """The caller holds the journal's exclusive writer lease for this lifetime."""

    def __init__(self, journal: Journal, client: SpotClient) -> None:
        self.journal = journal
        self.client = client

    async def _replay(
        self, events: Sequence[Mapping[str, Any]], claim: OrderClaim
    ) -> dict[str, Any] | None:
        prior = [
            event
            for event in events
            if event.get("kind") in {"claim", "cancel_claim"}
            and event.get("request_id") == claim.request_id
        ]
        if not prior:
            return None
        if len(prior) != 1 or not _matches(prior[0], claim):
            raise OperationRefused("request_id_conflict")
        outcomes = [
            event
            for event in events
            if event.get("kind") == "outcome" and event.get("event_key") == claim.key
        ]
        if not outcomes and not any(
            event.get("kind") == "dispatch" and event.get("event_key") == claim.key
            for event in events
        ):
            if not await self.journal.not_sent(claim.key, reason="pre_send_orphan"):
                raise OperationRefused("order_unresolved")
            return {
                "client_order_id": claim.key,
                "status": "not_sent",
                "reason": "pre_send_orphan",
            }
        if not outcomes:
            return {"client_order_id": claim.key, "status": "uncertain"}
        if len(outcomes) != 1 or not isinstance(outcomes[0].get("details"), Mapping):
            raise OperationRefused("journal_evidence_invalid")
        details = outcomes[0]["details"]
        if details.get("status") not in {"accepted", "uncertain", "not_sent"}:
            raise OperationRefused("journal_evidence_invalid")
        result = {"client_order_id": claim.key, "status": details["status"]}
        if details["status"] == "not_sent":
            reason = details.get("reason")
            if not isinstance(reason, str):
                raise OperationRefused("journal_evidence_invalid")
            result["reason"] = reason
        return result

    async def _check(
        self, claim: OrderClaim, confirmation: Confirmation, *, exclude_own: bool
    ) -> tuple[Book, date]:
        confirmation.check()
        if await self.journal.killed():
            raise OperationRefused("pilot_killed")
        filters = await self.client.exchange_info(claim.symbol)
        validate_filters(filters, claim.symbol, claim.price, claim.quantity)
        account = await self.client.readiness()
        book = await self.client.book(claim.symbol)
        events = await self.journal.events()
        if exclude_own:
            # The pending claim was already counted; check its terms against the
            # state immediately before this claim instead of counting it twice.
            events = [event for event in events if event.get("event_key") != claim.key]
        now = datetime.now(UTC)
        snapshot = project(events, now=now)
        base = claim.symbol.removesuffix("USDT")
        position = Position(
            orders_today=snapshot.orders_today,
            held_cost_usdt=snapshot.held_cost_usdt,
            open_buy_cost_usdt=snapshot.open_buy_cost_usdt,
            realized_pnl_today_usdt=snapshot.realized_pnl_today_usdt,
            held_base=snapshot.held_base.get(claim.symbol),
            open_sell_base=snapshot.open_sell_base.get(claim.symbol),
            account_free_base=account.balances.get(base, Decimal(0)),
            symbol_uncertain=claim.symbol in snapshot.uncertain_symbols,
        )
        check_order(
            Order(
                claim.symbol,
                claim.side,
                claim.origin,
                claim.price,
                claim.quantity,
                claim.line_price,
            ),
            book,
            position,
            now=now,
            monotonic_now=time.monotonic(),
        )
        confirmation.check()
        if await self.journal.killed():
            raise OperationRefused("pilot_killed")
        if (
            not 0
            <= time.monotonic() - book.request_started
            <= constants.LOCKED_LIMITS.quote_max_age_seconds
        ):
            raise Refused("book_stale")
        kst_day = now.astimezone(ZoneInfo("Asia/Seoul")).date()
        if kst_day != _kst_today():
            raise Refused("kst_day_changed")
        return book, kst_day

    async def _claim(self, claim: OrderClaim, confirmation: Confirmation) -> None:
        await self._check(claim, confirmation, exclude_own=False)
        if claim.side == "BUY" and await self.journal.global_entry_blocked():
            raise OperationRefused("global_safety_changed")
        if not await self.journal.claim_order(claim):
            raise OperationRefused("order_claim_conflict")

    async def place(
        self, claim: OrderClaim, confirmation: Confirmation
    ) -> dict[str, Any]:
        confirmation.check()
        if claim.request_id != confirmation.request_id:
            raise OperationRefused("confirm_order_mismatch")
        _validate_claim(claim)
        prior = await self._replay(await self.journal.events(), claim)
        if prior is not None:
            return prior
        if claim.side == "BUY":
            async with self.journal.global_entry_lock() as killed:
                if killed:
                    raise OperationRefused("global_killed")
                reason = await self.journal.prepare_global_entry()
                if reason is not None:
                    raise OperationRefused(reason)
                await self._claim(claim, confirmation)
        else:
            await self._claim(claim, confirmation)

        refused = "pre_send_refused"

        async def before_send() -> SendPermit | bool:
            nonlocal refused
            try:
                book, kst_day = await self._check(claim, confirmation, exclude_own=True)
                if claim.side == "BUY" and await self.journal.global_entry_blocked():
                    refused = "global_safety_changed"
                    return False
                if not await self.journal.dispatch(claim.key):
                    refused = "dispatch_conflict"
                    return False
                return SendPermit(book.request_started, kst_day)
            except (
                ClientError,
                FilterError,
                Refused,
                ProjectionError,
                OperationRefused,
            ) as exc:
                refused = str(exc)
                return False

        try:
            if claim.side == "BUY":
                async with self.journal.global_entry_lock() as killed:
                    if killed:
                        refused = "global_killed"
                        raise OperationRefused(refused)
                    reason = await self.journal.prepare_global_entry()
                    if reason is not None:
                        refused = reason
                        raise OperationRefused(reason)
                    response = await self.client.submit(
                        claim, confirm=confirmation.confirm, before_send=before_send
                    )
            else:
                response = await self.client.submit(
                    claim, confirm=confirmation.confirm, before_send=before_send
                )
        except PreWireRefused:
            # The client returned before invoking its HTTP transport. A crash
            # before this commit remains uncertain, but this durable proof
            # closes a known local refusal without inventing broker evidence.
            details = {
                "status": "not_sent",
                "reason": "pre_wire_refused",
                "proof": "client_pre_wire",
            }
            if not await self.journal.outcome(claim.key, details):
                raise OperationRefused("order_outcome_conflict")
            return {
                "client_order_id": claim.key,
                "status": "not_sent",
                "reason": "pre_wire_refused",
            }
        except (ClientError, OperationRefused):
            if await self.journal.not_sent(claim.key, reason=refused):
                return {
                    "client_order_id": claim.key,
                    "status": "not_sent",
                    "reason": refused,
                }
            await self.journal.outcome(claim.key, {"status": "uncertain"})
            return {"client_order_id": claim.key, "status": "uncertain"}

        status = "accepted" if _ack_matches(response, claim) else "uncertain"
        if not await self.journal.outcome(claim.key, {"status": status}):
            raise OperationRefused("order_outcome_conflict")
        if status == "accepted":
            # Only matching GET order + complete GET trades create fill events.
            # If evidence is unavailable, retain the reservation for reconcile.
            try:
                events = await self.journal.events()
                await PilotOperations(self.journal, self.client)._settle(
                    _claim(events, claim.key), events, confirmation
                )
            except (ClientError, OperationRefused, EvidenceError):
                pass
        return {"client_order_id": claim.key, "status": status}
