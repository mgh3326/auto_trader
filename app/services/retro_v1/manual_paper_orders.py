"""``manual_paper_orders`` — manual Alpaca paper ledger orders, one row each (read only).

The manual operator submit path (``alpaca_paper_submit_order``) writes only
``review.alpaca_paper_order_ledger``: no ``mock_strategy_orders`` episode and no
``execution_ledger`` row. ``mock_round_trips`` therefore never shows these
orders. This reader lists them so a paper round trip done by hand leaves a
retro/v1 trace.

Manual packets derive their key from the economics alone (``rob73-`` for equities,
``rob74-crypto-`` for crypto); automated submits fold in the decision identity
and use a different prefix. The foreground ORB runner has a dedicated
per-session namespace on alpaca_paper. Lab-account orders are out of scope.

A sell pairs with a buy through an explicit preview payload link. The rows must
share an account mode and symbol. ORB links also bind the session. A buy named by
two sells is ambiguous for all of them.

Fees are booked elsewhere (hk 6890, ``AlpacaPaperLedgerService``); this reader
only reports them. ``fee`` is given, with ``fee_currency`` and
``fee_reason=fee_booked``, only for a crypto order whose stored fee still matches
its stored fill; every other row keeps null with ``fee_unverified``. Net P&L
needs both fees of an explicit pair and a sell of exactly the quantity received.
Gross price P&L appears only on the sell of an explicit pair. The ledger keeps no
broker fill timestamp for manual orders, so ``broker_fill_time`` is null with a
``not_recorded`` unknown.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from decimal import Decimal, localcontext
from typing import Any

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.review import AlpacaPaperOrderLedger
from app.services.alpaca_paper_crypto_fee_evidence import (
    booked_fee_is_consistent,
    round_trip_net_pnl,
)
from app.services.orb_paper_order_ids import (
    ORB_ORDER_ID_PATTERN,
    ORB_SYMBOLS,
)
from app.services.retro_v1.envelope import (
    DEFAULT_LIMIT,
    MAX_SOURCE_ROWS,
    RetroReadError,
    Row,
    Unknowns,
    build_response,
    check_limit,
    dec,
    decode_cursor,
    guarded,
    iso,
    latest,
    make_ref,
    params_digest,
    read_snapshot,
)

#: Venue is the ledger account mode: the two paper accounts this reader covers.
VENUE_CURRENCY = {"alpaca_paper": "USD", "alpaca_paper_crypto": "USD"}
#: The manual submit keys (economics-only, see module docstring).
MANUAL_KEY_PREFIXES = ("rob73-", "rob74-crypto-")
#: Order rows only: plan, preview and validation rows are not orders. A final
#: reconcile flips the order's execution row to ``reconcile`` in place
#: (``AlpacaPaperLedgerService.record_final_reconcile``), so both kinds are orders.
ORDER_RECORD_KINDS = ("execution", "reconcile")
#: Explicit link used by legacy manual sells.
LINK_KEY = "source_buy_client_order_id"
_ZERO = Decimal("0")


def _venue_of(row: Any) -> str | None:
    if row.account_mode not in VENUE_CURRENCY:
        return None
    if row.record_kind not in ORDER_RECORD_KINDS or row.broker != "alpaca":
        return None
    key = str(row.client_order_id or "")
    if key.startswith(MANUAL_KEY_PREFIXES):
        return row.account_mode
    match = re.fullmatch(ORB_ORDER_ID_PATTERN, key)
    if match and row.account_mode == "alpaca_paper":
        symbol, leg = match.groups()
        try:
            date.fromisoformat(key[5:13])
        except ValueError:
            return None
        if symbol == row.execution_symbol and row.side == (
            "buy" if leg == "entry" else "sell"
        ):
            return row.account_mode
    return None


def _repeated_order_keys(rows: list[Any]) -> set[tuple[str, str]]:
    """``(account_mode, client_order_id)`` keys carried by more than one row."""
    seen: set[tuple[str, str]] = set()
    repeated: set[tuple[str, str]] = set()
    for row in rows:
        key = (row.account_mode, row.client_order_id)
        (repeated if key in seen else seen).add(key)
    return repeated


def _wanted_venues(venue: str | None) -> tuple[str, ...]:
    return (venue,) if venue is not None else tuple(VENUE_CURRENCY)


def _decimal(value: Any) -> Decimal | None:
    """A ledger numeric as ``Decimal``; a float is never trusted to be exact."""
    if value is None or isinstance(value, bool | float):
        return None
    try:
        parsed = value if isinstance(value, Decimal) else Decimal(str(value))
    except (ArithmeticError, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def _link_target(row: Any) -> str | None:
    payload = row.preview_payload
    if not isinstance(payload, dict):
        return None
    key = str(row.client_order_id or "")
    if re.fullmatch(ORB_ORDER_ID_PATTERN, key):
        expected = key.removesuffix("-exit") + "-entry"
        return (
            expected
            if key.endswith("-exit") and payload.get(LINK_KEY) == expected
            else None
        )
    value = payload.get(LINK_KEY)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _resolve_pairs(
    rows: list[Any], withheld: set[tuple[str, str]]
) -> dict[int, tuple[str, str | None, Any]]:
    """``row.id -> (pair_state, pair_reason, counterpart_row)`` from explicit links only.

    A key in ``withheld`` is ambiguous: its rows never pair, a buy with that key is
    not a counterpart, and a buy named by a withheld sell is ambiguous too.
    """
    buys = {
        (r.account_mode, r.execution_symbol, r.client_order_id): r
        for r in rows
        if r.side == "buy" and (r.account_mode, r.client_order_id) not in withheld
    }
    named_by: dict[int, list[Any]] = {}
    buy_by_id: dict[int, Any] = {}
    ambiguous: set[int] = set()
    for sell in rows:
        if sell.side != "sell":
            continue
        target = _link_target(sell)
        buy = (
            buys.get((sell.account_mode, sell.execution_symbol, target))
            if target is not None
            else None
        )
        if (sell.account_mode, sell.client_order_id) in withheld:
            # A withheld sell proves no pair, so the buy it names is ambiguous.
            if buy is not None:
                ambiguous.add(buy.id)
            continue
        if target is not None and (sell.account_mode, target) in withheld:
            ambiguous.add(sell.id)
            continue
        if buy is not None:
            named_by.setdefault(buy.id, []).append(sell)
            buy_by_id[buy.id] = buy

    pairs: dict[int, tuple[str, str | None, Any]] = {}
    for buy_id, sells in named_by.items():
        buy = buy_by_id[buy_id]
        if buy_id in ambiguous or len(sells) > 1:
            ambiguous.add(buy_id)
            ambiguous.update(sell.id for sell in sells)
        else:
            (sell,) = sells
            pairs[sell.id] = ("paired", None, buy)
            pairs[buy.id] = ("paired", None, sell)
    for row in rows:
        if row.id in pairs:
            continue
        if row.id in ambiguous:
            pairs[row.id] = ("unpaired", "ambiguous_manual_link", None)
        else:
            pairs[row.id] = ("unpaired", "unpaired_manual_order", None)
    return pairs


def _gross_price_pnl(buy: Any, sell: Any) -> Decimal | None:
    """``(sell_avg - buy_avg) x min(filled)``, exact; ``None`` if not provable."""
    buy_qty = _decimal(buy.filled_qty)
    sell_qty = _decimal(sell.filled_qty)
    buy_avg = _decimal(buy.filled_avg_price)
    sell_avg = _decimal(sell.filled_avg_price)
    if None in (buy_qty, sell_qty, buy_avg, sell_avg):
        return None
    if buy_qty <= _ZERO or sell_qty <= _ZERO:
        return None
    quantity = min(buy_qty, sell_qty)
    # Enough precision that a product of two 8-decimal ledger values stays exact.
    with localcontext() as context:
        context.prec = 80
        return (sell_avg - buy_avg) * quantity


def _booked_fee(row: Any) -> tuple[Decimal, str] | None:
    """``(amount, currency)`` of a booked fee that still matches the stored fill."""
    if row.account_mode != "alpaca_paper_crypto" or row.fee_evidence_reason:
        return None
    amount = _decimal(row.fee_amount)
    if not booked_fee_is_consistent(
        symbol=row.execution_symbol,
        side=row.side,
        filled_qty=_decimal(row.filled_qty),
        average_price=_decimal(row.filled_avg_price),
        fee_amount=amount,
        fee_currency=row.fee_currency,
        net_received_qty=_decimal(row.net_received_qty),
    ):
        return None
    return amount, row.fee_currency


def _net_pnl(row: Any, pair_state: str, counterpart: Any) -> tuple[Decimal | None, str]:
    """``(net_pnl, net_pnl_reason)``; a value only on a fully booked round trip."""
    sell_fee = _booked_fee(row)
    if sell_fee is None:
        return None, "fee_unverified"
    if pair_state != "paired" or row.side != "sell" or counterpart is None:
        return None, "not_paired_sell"
    if _booked_fee(counterpart) is None:
        return None, "fee_unverified"
    # ``_booked_fee`` proved the buy's quantities and the sell's price.
    sell_qty = _decimal(row.filled_qty)
    sell_avg = _decimal(row.filled_avg_price)
    buy_qty = _decimal(counterpart.filled_qty)
    buy_avg = _decimal(counterpart.filled_avg_price)
    net_received = _decimal(counterpart.net_received_qty)
    value = None
    if buy_avg is not None and buy_avg > _ZERO:
        value = round_trip_net_pnl(
            buy_qty=buy_qty,
            buy_price=buy_avg,
            buy_net_received_qty=net_received,
            exits=[(sell_qty, sell_avg, sell_fee[0])],
        )
    if value is None:
        return None, "round_trip_incomplete"
    return value, "net_computed"


def _order_row(
    row: Any, pair: tuple[str, str | None, Any]
) -> tuple[dict[str, Any], dict[str, str]]:
    venue = _venue_of(row)
    assert venue is not None  # filtered before pairing
    pair_state, pair_reason, counterpart = pair
    paired_ref = (
        make_ref("manual_order", counterpart.client_order_id)
        if counterpart is not None
        else None
    )
    gross = None
    gross_applies = pair_state == "paired" and row.side == "sell"
    if gross_applies and counterpart is not None:
        gross = _gross_price_pnl(counterpart, row)
    notional_sized = row.requested_notional is not None
    booked = _booked_fee(row)
    net_pnl, net_pnl_reason = _net_pnl(row, pair_state, counterpart)
    net_hint = {
        "not_paired_sell": "not_applicable",
        "round_trip_incomplete": "incomplete_evidence",
    }.get(net_pnl_reason, "not_recorded")
    hints: dict[str, str] = {
        "requested_quantity": "not_applicable" if notional_sized else "not_recorded",
        "requested_notional": "not_recorded" if notional_sized else "not_applicable",
        "filled_quantity": "not_recorded",
        "average_fill_price": "not_recorded",
        "submitted_at": "not_recorded",
        "broker_fill_time": "not_recorded",
        "broker_fill_time_basis": "not_recorded",
        "fee": "not_recorded",
        "net_pnl": net_hint,
        "paired_order_ref": "not_applicable",
        "pair_reason": "not_applicable",
        "gross_price_pnl": "not_recorded" if gross_applies else "not_applicable",
    }
    out: dict[str, Any] = {
        "order_ref": make_ref("manual_order", row.client_order_id),
        "origin": (
            "orb"
            if re.fullmatch(ORB_ORDER_ID_PATTERN, str(row.client_order_id or ""))
            else "manual"
        ),
        "venue": venue,
        "symbol": row.execution_symbol,
        "side": row.side,
        "mode": "mock",
        "basis": "recorded",
        "lifecycle_state": row.lifecycle_state,
        "currency": VENUE_CURRENCY[venue],
        "unit": "currency",
        "broker_order_bound": row.broker_order_id is not None,
        "requested_quantity": dec(row.requested_qty),
        "requested_notional": dec(row.requested_notional),
        "filled_quantity": dec(row.filled_qty),
        "average_fill_price": dec(row.filled_avg_price),
        "submitted_at": iso(row.submitted_at),
        # The ledger keeps no broker fill timestamp for manual orders.
        "broker_fill_time": None,
        "broker_fill_time_basis": None,
        "fee": None if booked is None else dec(booked[0]),
        "fee_reason": "fee_unverified" if booked is None else "fee_booked",
        "net_pnl": dec(net_pnl),
        "net_pnl_reason": net_pnl_reason,
        "pair_state": pair_state,
        "pair_reason": pair_reason,
        "paired_order_ref": paired_ref,
        "gross_price_pnl": dec(gross),
    }
    if booked is not None:
        # The fee is in this currency (the base asset for a buy), not in USD.
        out["fee_currency"] = booked[1]
    return out, hints


async def read_manual_paper_orders(
    session: AsyncSession,
    *,
    venue: str | None = None,
    limit: int = DEFAULT_LIMIT,
    cursor: str | None = None,
) -> dict[str, Any]:
    check_limit(limit)
    if venue is not None and venue not in VENUE_CURRENCY:
        raise RetroReadError("validation_error")
    digest = params_digest(op="manual_paper_orders", venue=venue)
    offset = decode_cursor(cursor, digest)
    unknowns = Unknowns()
    as_of = datetime.now(UTC)
    order = AlpacaPaperOrderLedger
    async with read_snapshot(session):

        async def read() -> list[Any]:
            # One row past the cap: a read that reaches it is cut off, so the
            # orders it would show are incomplete and must not be presented.
            accounts = list(_wanted_venues(venue))
            stmt = (
                select(order)
                .where(
                    order.record_kind.in_(ORDER_RECORD_KINDS),
                    order.broker == "alpaca",
                    order.account_mode.in_(accounts),
                    or_(
                        *(
                            order.client_order_id.startswith(prefix)
                            for prefix in MANUAL_KEY_PREFIXES
                        ),
                        and_(
                            order.account_mode == "alpaca_paper",
                            order.client_order_id.op("~")(ORB_ORDER_ID_PATTERN),
                            or_(
                                *(
                                    and_(
                                        order.execution_symbol == symbol,
                                        order.side == side,
                                        order.client_order_id.endswith(
                                            f"-{symbol}-{leg}"
                                        ),
                                    )
                                    for symbol in ORB_SYMBOLS
                                    for side, leg in (
                                        ("buy", "entry"),
                                        ("sell", "exit"),
                                    )
                                )
                            ),
                        ),
                    ),
                )
                .order_by(order.id)
                .limit(MAX_SOURCE_ROWS + 1)
            )
            return list((await session.execute(stmt)).scalars().all())

        found, ok = await guarded(
            session, unknowns, "source.alpaca_paper_order_ledger", read, []
        )

    complete = ok and len(found) <= MAX_SOURCE_ROWS
    if ok and not complete:
        unknowns.note("source.alpaca_paper_order_ledger", "unavailable")
    # Re-assert the predicates in Python: defence in depth, as the other readers do.
    manual = (
        [row for row in found if _venue_of(row) in _wanted_venues(venue)]
        if complete
        else []
    )
    # Two rows under one key (an execution row re-inserted after a final-reconcile
    # flip) cannot be told apart by the key, which is the only link a sell has.
    # Withhold only those rows; every other order stays listed, and the total is
    # unknown because the withheld rows are not counted.
    withheld = _repeated_order_keys(manual)
    if withheld:
        unknowns.note("source.alpaca_paper_order_ledger", "incomplete_evidence")
    pairs = _resolve_pairs(manual, withheld)
    shown = [
        row for row in manual if (row.account_mode, row.client_order_id) not in withheld
    ]
    shown.sort(key=lambda row: (row.created_at, row.id))
    rows: list[Row] = [_order_row(row, pairs[row.id]) for row in shown]
    return build_response(
        as_of=as_of,
        data_as_of=latest(
            value
            for row in manual
            for value in (row.submitted_at, row.reconciled_at, row.created_at)
        ),
        rows=rows,
        total=len(rows) if complete and not withheld else None,
        limit=limit,
        cursor=cursor,
        digest=digest,
        offset=offset,
        unknowns=unknowns,
    )
