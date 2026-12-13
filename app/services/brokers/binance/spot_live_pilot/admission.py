"""Fenced placement of one Binance spot pilot order."""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime
from decimal import Decimal, localcontext
from typing import Any
from zoneinfo import ZoneInfo

from . import constants
from .client import (
    ClientError,
    ExchangeRejected,
    PreWireRefused,
    SendPermit,
    SpotClient,
    _kst_today,
)
from .evidence import EvidenceError, _decimal
from .filters import FilterError, ceil_to_price_tick, validate_filters
from .guards import Book, Order, Position, Refused, _number, check_order
from .journal import FenceRefused, Journal, OrderClaim
from .operations import Confirmation, OperationRefused, PilotOperations, _claim
from .projection import ProjectionError, project
from .rejections import valid_proof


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
    stored_price = row.get("limit_price")
    if claim.origin == "fillwire":
        details = row.get("details")
        try:
            stored_price = (
                _decimal(details.get("requested_limit_price"), positive=True)
                if isinstance(details, Mapping)
                else None
            )
        except EvidenceError:
            return False
    return (
        row.get("kind") == "claim"
        and row.get("event_key") == claim.key
        and row.get("symbol") == claim.symbol
        and row.get("side") == claim.side
        and row.get("origin") == claim.origin
        and row.get("time_in_force") == claim.time_in_force
        and stored_price == claim.price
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

    async def _refresh_symbol(
        self,
        events: Sequence[Mapping[str, Any]],
        symbol: str,
        confirmation: Confirmation,
    ) -> list[Mapping[str, Any]]:
        """Refresh potentially open owned orders with matching GET evidence."""
        current = list(events)
        for claim in events:
            if claim.get("kind") != "claim" or claim.get("symbol") != symbol:
                continue
            key = claim.get("event_key")
            dispatch = any(
                row.get("kind") == "dispatch" and row.get("event_key") == key
                for row in current
            )
            outcome = next(
                (
                    row
                    for row in current
                    if row.get("kind") == "outcome" and row.get("event_key") == key
                ),
                None,
            )
            if not dispatch or (
                outcome is not None
                and isinstance(outcome.get("details"), Mapping)
                and outcome["details"].get("status") in {"not_sent", "rejected"}
            ):
                continue
            observations = [
                row
                for row in current
                if row.get("kind") == "observation" and row.get("event_key") == key
            ]
            if (
                observations
                and isinstance(observations[-1].get("details"), Mapping)
                and observations[-1]["details"].get("status")
                in {"FILLED", "CANCELED", "REJECTED", "EXPIRED", "EXPIRED_IN_MATCH"}
            ):
                continue
            try:
                await PilotOperations(self.journal, self.client)._settle(
                    claim, current, confirmation
                )
            except (ClientError, OperationRefused, EvidenceError):
                raise OperationRefused("order_refresh_unavailable") from None
            current = await self.journal.events()
        return current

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
        if details.get("status") not in {
            "accepted",
            "uncertain",
            "not_sent",
            "rejected",
        }:
            raise OperationRefused("journal_evidence_invalid")
        if details["status"] == "rejected" and not valid_proof(details, "POST"):
            raise OperationRefused("journal_evidence_invalid")
        result = {"client_order_id": claim.key, "status": details["status"]}
        if details["status"] in {"not_sent", "rejected"}:
            reason = details.get("reason")
            if not isinstance(reason, str):
                raise OperationRefused("journal_evidence_invalid")
            result["reason"] = reason
        return result

    async def _check(
        self, claim: OrderClaim, confirmation: Confirmation, *, exclude_own: bool
    ) -> tuple[Book, date, OrderClaim]:
        confirmation.check()
        if await self.journal.killed():
            raise OperationRefused("pilot_killed")
        events = await self._refresh_symbol(
            await self.journal.events(), claim.symbol, confirmation
        )
        filters = await self.client.exchange_info(claim.symbol)
        account = await self.client.readiness()
        book = await self.client.book(claim.symbol)
        if claim.origin == "fillwire":
            line = _number(claim.line_price, positive=True)
            bid = _number(book.bid, positive=True)
            with localcontext() as context:
                context.prec = 100
                floor = max(
                    bid * constants.LOCKED_LIMITS.exit_bid_factor,
                    line * constants.LOCKED_LIMITS.exit_line_factor,
                )
            if not exclude_own:
                claim = replace(
                    claim,
                    price=ceil_to_price_tick(filters, claim.symbol, floor),
                    details={
                        **claim.details,
                        "requested_limit_price": format(claim.price, "f"),
                    },
                )
            elif claim.price < floor:
                claim = replace(
                    claim, price=ceil_to_price_tick(filters, claim.symbol, floor)
                )
        validate_filters(filters, claim.symbol, claim.price, claim.quantity)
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
            account_free_quote=account.balances.get("USDT", Decimal(0)),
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
        return book, kst_day, claim

    @staticmethod
    def _final_check(book: Book, kst_day: date, confirmation: Confirmation) -> None:
        confirmation.check()
        if (
            not 0
            <= time.monotonic() - book.request_started
            <= constants.LOCKED_LIMITS.quote_max_age_seconds
        ):
            raise Refused("book_stale")
        if kst_day != _kst_today():
            raise Refused("kst_day_changed")

    async def _claim(self, claim: OrderClaim, confirmation: Confirmation) -> OrderClaim:
        book, kst_day, claim = await self._check(claim, confirmation, exclude_own=False)
        try:
            async with self.journal.entry_fence(buy=claim.side == "BUY"):
                self._final_check(book, kst_day, confirmation)
                if not await self.journal.claim_order(claim):
                    raise OperationRefused("order_claim_conflict")
        except FenceRefused as exc:
            raise OperationRefused(str(exc)) from None
        return claim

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
            # Refresh known P7 orders before the existing shared checker sees
            # them. If a GET cannot prove their state, still invoke the normal
            # checker so its existing unknown-evidence latch is not suppressed.
            events = await self.journal.events()
            symbols = {
                row.get("symbol")
                for row in events
                if row.get("kind") == "claim" and isinstance(row.get("symbol"), str)
            }
            for symbol in sorted(symbols):
                try:
                    events = await self._refresh_symbol(events, symbol, confirmation)
                except OperationRefused:
                    pass
            reason = await self.journal.prepare_global_entry()
            if reason is not None:
                raise OperationRefused(reason)
            claim = await self._claim(claim, confirmation)
        else:
            claim = await self._claim(claim, confirmation)

        refused = "pre_send_refused"
        sent_claim = claim

        async def before_send() -> SendPermit | bool:
            nonlocal refused, sent_claim
            try:
                book, kst_day, final_claim = await self._check(
                    claim, confirmation, exclude_own=True
                )
                async with self.journal.entry_fence(buy=claim.side == "BUY"):
                    self._final_check(book, kst_day, confirmation)
                    details = (
                        {"effective_limit_price": format(final_claim.price, "f")}
                        if claim.origin == "fillwire"
                        else {}
                    )
                    if not await self.journal.dispatch(claim.key, details=details):
                        refused = "dispatch_conflict"
                        return False
                sent_claim = final_claim
                return SendPermit(
                    book.request_started,
                    kst_day,
                    final_claim.price if claim.origin == "fillwire" else None,
                )
            except (
                ClientError,
                FilterError,
                Refused,
                ProjectionError,
                OperationRefused,
                FenceRefused,
            ) as exc:
                refused = str(exc)
                return False

        async def before_wire() -> bool:
            return await self.journal.wire_permitted(buy=claim.side == "BUY")

        try:
            if claim.side == "BUY":
                reason = await self.journal.prepare_global_entry()
                if reason is not None:
                    refused = reason
                    raise OperationRefused(reason)
                response = await self.client.submit(
                    claim,
                    confirm=confirmation.confirm,
                    before_send=before_send,
                    before_wire=before_wire,
                )
            else:
                response = await self.client.submit(
                    claim,
                    confirm=confirmation.confirm,
                    before_send=before_send,
                    before_wire=before_wire,
                )
        except ExchangeRejected as exc:
            if not valid_proof(exc.proof, "POST") or not await self.journal.outcome(
                claim.key, exc.proof
            ):
                raise OperationRefused("order_outcome_conflict") from None
            return {
                "client_order_id": claim.key,
                "status": "rejected",
                "reason": exc.proof["reason"],
            }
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

        status = "accepted" if _ack_matches(response, sent_claim) else "uncertain"
        outcome: dict[str, Any] = {"status": status}
        if status == "accepted" and isinstance(response, Mapping):
            # Identity is bound by a matching ACK, but fills still require a
            # matching GET and complete trade evidence.
            outcome["order_id"] = response["orderId"]
        if not await self.journal.outcome(claim.key, outcome):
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
