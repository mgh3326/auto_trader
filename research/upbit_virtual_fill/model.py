"""Pure virtual fill against the displayed top of book (hk 7591).

A decision fills only against the best displayed price and its displayed size at
the decision time. A buy crosses the best ask, a sell crosses the best bid, both
at the displayed price. A bar touching a price is not a fill, and no later book,
bar or news enters a decision: the inputs are the ones given at ``decided_at``.

Deeper levels are never walked. A remainder beyond the top size is reported as
unfilled, not filled at a guessed price. No order of any kind is created here.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_DOWN, Decimal
from typing import Any

from research.upbit_virtual_fill import contracts as c

_ONE = Decimal(1)


@dataclass(frozen=True, slots=True)
class TopBook:
    """The displayed best prices and, when recorded, their sizes at one instant.

    ``observed_at`` is when our side received the frame. ``exchange_time`` is the
    exchange timestamp, which Upbit documents as the query time (hk 6371), so it
    is informational and never used as a fill clock.
    """

    source: str
    observed_at: datetime
    best_bid: Decimal | None
    best_ask: Decimal | None
    bid_size: Decimal | None = None
    ask_size: Decimal | None = None
    exchange_time: datetime | None = None


@dataclass(frozen=True, slots=True)
class Holdings:
    """Base-currency holdings and the moment they were confirmed."""

    quantity: Decimal
    confirmed_at: datetime
    source: str


@dataclass(frozen=True, slots=True)
class Decision:
    decision_id: str
    market: str
    side: str
    decided_at: datetime
    limit_price: Decimal
    quantity: Decimal
    #: Buy only: KRW available at the decision, fee included in the budget.
    available_krw: Decimal | None = None
    #: Sell only: holdings confirmed by a source, or ``None`` when none was.
    holdings: Holdings | None = None


@dataclass(frozen=True, slots=True)
class FillResult:
    decision_id: str
    market: str
    side: str
    decided_at: datetime
    outcome: str
    reasons: tuple[str, ...]
    book_source: str
    book_observed_at: datetime | None
    best_bid: Decimal | None
    best_ask: Decimal | None
    top_size: Decimal | None
    requested_quantity: Decimal
    capped_quantity: Decimal | None
    filled_quantity: Decimal | None
    fill_price: Decimal | None
    gross_krw: Decimal | None
    fee_krw: Decimal | None
    #: Negative for a buy (KRW spent, fee included), positive for a sell (KRW
    #: received, fee deducted). ``None`` whenever no fill is proven.
    cash_flow_krw: Decimal | None
    remainder_quantity: Decimal | None

    def as_dict(self) -> dict[str, object]:
        def text(value: Decimal | None) -> str | None:
            return None if value is None else format(value.normalize(), "f")

        return {
            "decision_id": self.decision_id,
            "market": self.market,
            "side": self.side,
            "decided_at": self.decided_at.isoformat(),
            "outcome": self.outcome,
            "reasons": list(self.reasons),
            "book_source": self.book_source,
            "book_observed_at": (
                None
                if self.book_observed_at is None
                else self.book_observed_at.isoformat()
            ),
            "best_bid": text(self.best_bid),
            "best_ask": text(self.best_ask),
            "top_size": text(self.top_size),
            "requested_quantity": text(self.requested_quantity),
            "capped_quantity": text(self.capped_quantity),
            "filled_quantity": text(self.filled_quantity),
            "fill_price": text(self.fill_price),
            "gross_krw": text(self.gross_krw),
            "fee_krw": text(self.fee_krw),
            "cash_flow_krw": text(self.cash_flow_krw),
            "remainder_quantity": text(self.remainder_quantity),
            "fee_rate_per_side": text(c.FEE_RATE_PER_SIDE),
        }


def floor_quantity(quantity: Decimal) -> Decimal:
    return quantity.quantize(c.QUANTITY_QUANT, rounding=ROUND_DOWN)


def validate(decision: Decision) -> None:
    """Refuse malformed decisions before any judgement (raises ``ValueError``)."""
    if decision.side not in ("buy", "sell"):
        raise ValueError(f"{decision.decision_id}: side must be buy or sell")
    if decision.decided_at.tzinfo is None:
        raise ValueError(f"{decision.decision_id}: decided_at needs a timezone")
    if not decision.limit_price.is_finite() or decision.limit_price <= 0:
        raise ValueError(f"{decision.decision_id}: limit_price must be positive")
    if not decision.quantity.is_finite() or decision.quantity < c.QUANTITY_QUANT:
        raise ValueError(f"{decision.decision_id}: quantity below one unit")
    if decision.side == "buy":
        if decision.available_krw is None or decision.available_krw < 0:
            raise ValueError(f"{decision.decision_id}: buy needs available_krw >= 0")
    elif decision.holdings is not None and decision.holdings.quantity < 0:
        raise ValueError(f"{decision.decision_id}: holdings quantity is negative")


def _result(
    decision: Decision,
    *,
    outcome: str,
    reasons: list[str],
    book: TopBook | None,
    capped: Decimal | None = None,
    filled: Decimal | None = None,
    fill_price: Decimal | None = None,
    gross: Decimal | None = None,
    fee: Decimal | None = None,
    cash: Decimal | None = None,
) -> FillResult:
    requested = floor_quantity(decision.quantity)
    remainder = None if filled is None else requested - filled
    return FillResult(
        decision_id=decision.decision_id,
        market=decision.market,
        side=decision.side,
        decided_at=decision.decided_at,
        outcome=outcome,
        reasons=tuple(reasons),
        book_source=c.SOURCE_NONE if book is None else book.source,
        book_observed_at=None if book is None else book.observed_at,
        best_bid=None if book is None else book.best_bid,
        best_ask=None if book is None else book.best_ask,
        top_size=None
        if book is None
        else (book.ask_size if decision.side == "buy" else book.bid_size),
        requested_quantity=decision.quantity,
        capped_quantity=capped,
        filled_quantity=filled,
        fill_price=fill_price,
        gross_krw=gross,
        fee_krw=fee,
        cash_flow_krw=cash,
        remainder_quantity=remainder,
    )


def _no_book(decision: Decision, reason: str, book: TopBook | None) -> FillResult:
    return _result(decision, outcome=c.OUTCOME_NO_BOOK, reasons=[reason], book=book)


def _buy(decision: Decision, book: TopBook) -> FillResult:
    ask = book.best_ask
    if ask is None:
        return _no_book(decision, c.REASON_NO_ASK, book)
    if ask > decision.limit_price:
        return _result(
            decision,
            outcome=c.OUTCOME_NOT_CROSSED,
            reasons=[c.REASON_ASK_ABOVE_LIMIT],
            book=book,
        )
    assert decision.available_krw is not None  # validate() guarantees it
    requested = floor_quantity(decision.quantity)
    by_funds = floor_quantity(
        decision.available_krw / (ask * (_ONE + c.FEE_RATE_PER_SIDE))
    )
    reasons: list[str] = []
    capped = requested
    if by_funds < requested:
        capped = by_funds
        reasons.append(c.REASON_CAPPED_BY_FUNDS)
    if capped <= 0:
        return _result(
            decision,
            outcome=c.OUTCOME_ZERO_FUNDS,
            reasons=[c.REASON_FUNDS_BELOW_ONE_UNIT],
            book=book,
            capped=capped,
        )
    if book.ask_size is None:
        return _result(
            decision,
            outcome=c.OUTCOME_SIZE_UNKNOWN,
            reasons=[*reasons, c.REASON_TOP_SIZE_UNRECORDED],
            book=book,
            capped=capped,
        )
    if book.ask_size <= 0:
        return _no_book(decision, c.REASON_TOP_SIZE_ZERO, book)
    filled = min(capped, floor_quantity(book.ask_size))
    gross = filled * ask
    fee = gross * c.FEE_RATE_PER_SIDE
    outcome = c.OUTCOME_FILLED if filled == requested else c.OUTCOME_PARTIAL
    return _result(
        decision,
        outcome=outcome,
        reasons=reasons,
        book=book,
        capped=capped,
        filled=filled,
        fill_price=ask,
        gross=gross,
        fee=fee,
        cash=-(gross + fee),
    )


def is_usable(decision: Decision, book: TopBook | None) -> bool:
    """Whether ``book`` may judge ``decision``: received no later than the decision
    and no earlier than the decision minus ``BOOK_MAX_AGE``."""
    if book is None or book.observed_at > decision.decided_at:
        return False
    return decision.decided_at - book.observed_at <= c.BOOK_MAX_AGE


def _holdings_refusal(decision: Decision, book: TopBook | None) -> FillResult | None:
    """A sell needs holdings confirmed at or before the decision. Checked before
    any book, so an ineligible sell is never reported as missing market data."""
    holdings = decision.holdings
    if holdings is None:
        return _result(
            decision,
            outcome=c.OUTCOME_NO_CONFIRMED_HOLDINGS,
            reasons=[c.REASON_NO_HOLDINGS],
            book=book,
        )
    if holdings.confirmed_at > decision.decided_at:
        return _result(
            decision,
            outcome=c.OUTCOME_NO_CONFIRMED_HOLDINGS,
            reasons=[c.REASON_HOLDINGS_AFTER_DECISION],
            book=book,
        )
    if floor_quantity(holdings.quantity) <= 0:
        return _result(
            decision,
            outcome=c.OUTCOME_NO_CONFIRMED_HOLDINGS,
            reasons=[c.REASON_HOLDINGS_ZERO],
            book=book,
        )
    return None


def _sell(decision: Decision, book: TopBook) -> FillResult:
    bid = book.best_bid
    if bid is None:
        return _no_book(decision, c.REASON_NO_BID, book)
    assert decision.holdings is not None  # _holdings_refusal ran first
    held = floor_quantity(decision.holdings.quantity)
    if bid < decision.limit_price:
        return _result(
            decision,
            outcome=c.OUTCOME_NOT_CROSSED,
            reasons=[c.REASON_BID_BELOW_LIMIT],
            book=book,
        )
    requested = floor_quantity(decision.quantity)
    reasons: list[str] = []
    capped = requested
    if held < requested:
        capped = held
        reasons.append(c.REASON_CAPPED_BY_HOLDINGS)
    if book.bid_size is None:
        return _result(
            decision,
            outcome=c.OUTCOME_SIZE_UNKNOWN,
            reasons=[*reasons, c.REASON_TOP_SIZE_UNRECORDED],
            book=book,
            capped=capped,
        )
    if book.bid_size <= 0:
        return _no_book(decision, c.REASON_TOP_SIZE_ZERO, book)
    filled = min(capped, floor_quantity(book.bid_size))
    gross = filled * bid
    fee = gross * c.FEE_RATE_PER_SIDE
    outcome = c.OUTCOME_FILLED if filled == requested else c.OUTCOME_PARTIAL
    return _result(
        decision,
        outcome=outcome,
        reasons=reasons,
        book=book,
        capped=capped,
        filled=filled,
        fill_price=bid,
        gross=gross,
        fee=fee,
        cash=gross - fee,
    )


def simulate(decision: Decision, book: TopBook | None) -> FillResult:
    """Judge one decision against the book held at its decision time.

    A sell is judged on its holdings first, then on the book. A buy is judged on
    the book.
    """
    validate(decision)
    if decision.side == "sell":
        refusal = _holdings_refusal(decision, book)
        if refusal is not None:
            return refusal
    if not is_usable(decision, book):
        if book is not None and book.observed_at > decision.decided_at:
            return _no_book(decision, c.REASON_BOOK_AFTER_DECISION, book)
        return _no_book(decision, c.REASON_NO_BOOK_AT_DECISION, book)
    if decision.side == "buy":
        return _buy(decision, book)
    return _sell(decision, book)


def summarize(results: list[FillResult]) -> dict[str, Any]:
    """Count outcomes. Every closed outcome appears, zero when unseen."""
    counts = dict.fromkeys(c.FILL_OUTCOMES, 0)
    for result in results:
        counts[result.outcome] += 1
    return {"decisions": len(results), "outcomes": counts}
