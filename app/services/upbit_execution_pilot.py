"""Manual, account-bound Upbit P1 execution-quality experiment."""

from __future__ import annotations

import asyncio
import logging
import os
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import text

from app.core.upbit_tick import is_on_upbit_krw_tick, upbit_krw_tick
from app.services.pilot_safety.level_plan_pick import (
    LevelPlanPick,
    LevelPlanRefused,
    PlanLoader,
    check_plan,
    load_newest_live_plan,
)
from app.services.upbit_execution_pilot_journal import (
    Journal,
    PilotBusy,
    cancel_allowed,
)

logger = logging.getLogger(__name__)
KST = ZoneInfo("Asia/Seoul")
MARKETS = ("KRW-BTC", "KRW-ETH")
ARMS = ("taker_now", "join_touch", "inside_tick")
ORDER_CAP = Decimal(200_000)
DAY_ORDERS = 40
DAY_LOSS = Decimal(100_000)
EXPOSURE_CAP = Decimal(2_000_000)
END = date(2026, 12, 31)
ENABLE = "UPBIT_EXECUTION_PILOT_ENABLED"
HOLD = timedelta(minutes=15)
REST = timedelta(seconds=60)
#: hk 8442: the level plan market whose live plans may pick the P1 entry market.
PLAN_MARKET = "upbit"
#: hk 8442: the terminal state of a plan buy whose send marker committed but whose
#: pre-send hook then refused (the plan expired), so the transport never started.
ABORTED_AFTER_MARKER = "not_sent_after_marker"
#: hk 8442: the whole post-marker terminal settlement (append, read-back, one
#: retry) is bounded by this deadline; past it the leg stays reserved.
ABORT_SETTLE_DEADLINE = timedelta(seconds=20)
# hk 8442: a plan read that does not return by this deadline is ``plan_unreadable``
# (new entry blocked), so claim recovery and exits are never held up by it.
PLAN_READ_DEADLINE = timedelta(seconds=10)


def plan_expired(pick: LevelPlanPick | None) -> bool:
    """A plan without a known expiry, or past it, is expired (hk 8442)."""
    return pick is None or pick.valid_until is None or now() >= pick.valid_until


def assert_limits() -> None:
    if (ORDER_CAP, DAY_ORDERS, DAY_LOSS, EXPOSURE_CAP, END) != (
        200_000,
        40,
        100_000,
        2_000_000,
        date(2026, 12, 31),
    ):
        raise RuntimeError("pilot_limits_changed")


def now() -> datetime:
    return datetime.now(KST)


def entry_window_open(current: datetime) -> bool:
    return (current + HOLD + 2 * REST).date() <= END


def decimal(value: Any) -> Decimal:
    number = Decimal(str(value))
    if not number.is_finite() or number < 0:
        raise ValueError("invalid_broker_number")
    return number


def price_for(arm: str, side: str, book: dict) -> Decimal | None:

    touch = book["orderbook_units"][0]
    bid, ask = decimal(touch["bid_price"]), decimal(touch["ask_price"])
    if (
        bid < 100
        or bid >= ask
        or not is_on_upbit_krw_tick(bid)
        or not is_on_upbit_krw_tick(ask)
    ):
        raise ValueError("invalid_book")
    own, opposite = (bid, ask) if side == "buy" else (ask, bid)
    if arm == "taker_now":
        return opposite
    if arm == "join_touch":
        return own
    candidate = (
        bid + upbit_krw_tick(bid) if side == "buy" else ask - upbit_krw_tick(ask - 1)
    )
    return candidate if bid < candidate < ask else None


def terminal_evidence(order: dict, claim: dict) -> dict | None:
    from uuid import UUID

    UUID(order["uuid"])
    order_type = claim.get("order_type", "limit")
    if (
        order.get("identifier") != claim["key"]
        or order["market"] != claim["market"]
        or order["side"] != ("bid" if claim["side"] == "buy" else "ask")
        or order["ord_type"] != order_type
        or (
            order_type == "limit" and decimal(order["price"]) != decimal(claim["price"])
        )
        or decimal(order["volume"]) != decimal(claim["quantity"])
    ):
        raise ValueError("order_identity_mismatch")
    if order["state"] == "wait":
        return None
    if order["state"] not in {"done", "cancel"}:
        raise ValueError("unknown_order_state")
    if type(order["trades_count"]) is not int:
        raise ValueError("invalid_trade_count")
    quantity = decimal(order["executed_volume"])
    trades = order["trades"]
    if (
        not isinstance(trades, list)
        or len(trades) != order["trades_count"]
        or len({UUID(trade["uuid"]) for trade in trades}) != len(trades)
        or sum(decimal(trade["volume"]) for trade in trades) != quantity
        or quantity > decimal(claim["quantity"])
    ):
        raise ValueError("incomplete_trade_evidence")
    if any(
        trade["market"] != claim["market"]
        or not decimal(trade["volume"])
        or not decimal(trade["funds"])
        for trade in trades
    ):
        raise ValueError("invalid_trade_evidence")
    fill_times = [datetime.fromisoformat(trade["created_at"]) for trade in trades]
    if any(at.utcoffset() is None or at > now() for at in fill_times):
        raise ValueError("invalid_trade_time")
    return {
        "uuid": order["uuid"],
        "last_fill_at": max(fill_times).isoformat() if fill_times else None,
        "state": order["state"],
        "quantity": str(quantity),
        "funds": str(sum((decimal(t["funds"]) for t in trades), Decimal(0))),
        "fee": str(decimal(order["paid_fee"])),
        "trades": [
            {key: trade[key] for key in ("uuid", "volume", "funds", "created_at")}
            for trade in trades
        ],
    }


def pnl_by_kst_day(
    entry: dict, fills: list[dict]
) -> tuple[dict[str, Decimal], dict[str, Decimal]]:
    cost_per_unit = (decimal(entry["funds"]) + decimal(entry["fee"])) / decimal(
        entry["quantity"]
    )
    totals: dict[str, Decimal] = defaultdict(Decimal)
    fee_uncertainty: dict[str, Decimal] = defaultdict(Decimal)
    for fill in fills:
        funds, fee = decimal(fill["funds"]), decimal(fill["fee"])
        remaining_fee = fee
        trades = fill["trades"]
        fee_by_day: dict[str, Decimal] = defaultdict(Decimal)
        for index, trade in enumerate(trades):
            proceeds = decimal(trade["funds"])
            trade_fee = (
                remaining_fee if index == len(trades) - 1 else fee * proceeds / funds
            )
            remaining_fee -= trade_fee
            day = (
                datetime.fromisoformat(trade["created_at"])
                .astimezone(KST)
                .date()
                .isoformat()
            )
            fee_by_day[day] += trade_fee
            totals[day] += (
                proceeds - trade_fee - cost_per_unit * decimal(trade["volume"])
            )
        if len(fee_by_day) > 1:
            # A date's actual fee could be greater than its proportional allocation.
            for day, allocated in fee_by_day.items():
                fee_uncertainty[day] += max(fee - allocated, Decimal(0))
    return dict(totals), dict(fee_uncertainty)


async def pick_level_plan(
    level_plan_id: object, *, loader: PlanLoader = load_newest_live_plan
) -> LevelPlanPick:
    """hk 8442: read one live ``upbit`` level plan for the P1 entry (read only).

    The plan picks the market (KRW-BTC or KRW-ETH only) and tags the buy claim;
    the entry also waits for the plan's own trigger (touch ask at or below the
    plan buy limit). Pricing arms, caps, gates and the journal are P1's own.
    Expiry is judged at the time the read returns, and the read is bounded by
    :data:`PLAN_READ_DEADLINE` (a timeout raises ``TimeoutError``).
    """
    if (
        isinstance(level_plan_id, bool)
        or not isinstance(level_plan_id, int)
        or level_plan_id <= 0
    ):
        raise LevelPlanRefused("plan_id_invalid")
    row = await asyncio.wait_for(
        loader(level_plan_id), PLAN_READ_DEADLINE.total_seconds()
    )
    return check_plan(
        row,
        market=PLAN_MARKET,
        pilot_symbols=MARKETS,
        now=now(),
        requested_id=level_plan_id,
    )


async def run_once(
    journal: Journal,
    *,
    account: str,
    confirm: bool,
    level_plan_id: int | None = None,
    plan_loader: PlanLoader = load_newest_live_plan,
) -> dict:
    assert_limits()
    if os.environ.get(ENABLE) != "true" or confirm is not True:
        return {"state": "dry_run"}
    pick = None
    plan_refusal = None
    if level_plan_id is not None:
        # A refused plan id blocks only a new entry: claim recovery and the exit
        # or handoff of an open buy still run, and the refusal itself writes
        # nothing.
        try:
            pick = await pick_level_plan(level_plan_id, loader=plan_loader)
        except LevelPlanRefused as refused:
            plan_refusal = refused.reason
        except Exception:  # noqa: BLE001 - an unreadable plan blocks entry only.
            plan_refusal = "plan_unreadable"
    try:
        async with journal.runner_lock() as lock:
            return await _run_once(
                journal,
                lock,
                account=account,
                confirm=confirm,
                pick=pick,
                plan_refusal=plan_refusal,
            )
    except PilotBusy:
        return {"state": "pilot_busy"}


async def _run_once(
    journal: Journal,
    lock,
    *,
    account: str,
    confirm: bool,
    pick: LevelPlanPick | None = None,
    plan_refusal: str | None = None,
) -> dict:
    from app.mcp_server.tooling.crypto_prevalidated_wire import PrevalidatedCryptoWire
    from app.mcp_server.tooling.order_execution import _place_order_impl
    from app.mcp_server.tooling.orders_modify_cancel import cancel_order_impl
    from app.services.brokers.kis.pre_send import PreSendFreshnessError
    from app.services.brokers.upbit.client import fetch_my_coins
    from app.services.brokers.upbit.orders import (
        fetch_order_by_identifier,
        fetch_order_detail,
        fetch_pending_orders,
    )
    from app.services.strategy_sleeves.account_binding import (
        configured_upbit_account_ref,
    )
    from app.services.upbit_orderbook import fetch_orderbook

    assert_limits()
    if os.environ.get(ENABLE) != "true" or confirm is not True:
        return {"state": "dry_run"}
    if not account or configured_upbit_account_ref() != account:
        return {"state": "account_mismatch"}

    async def record(kind: str, **fields: Any) -> dict:
        return await journal.append(kind, at=now(), **fields)

    events = await journal.events()
    if not events or events[0].get("account_ref") != account:
        return {"state": "account_mismatch"}
    claims = [event for event in events if event["kind"] == "claim"]
    if any(claim.get("account_ref") != account for claim in claims):
        return {"state": "account_mismatch"}
    terminals = {event["key"]: event for event in events if event["kind"] == "terminal"}
    send_times = {
        event["key"]: event["at"] for event in events if event["kind"] == "send_entered"
    }
    cancel_events: dict[str, list[dict]] = defaultdict(list)
    for event in events:
        if event["kind"] in {"cancel_entered", "cancel_result"}:
            cancel_events[event["key"]].append(event)

    async def fence(*, submit: bool) -> None:
        await lock.execute(text("SELECT 1"))
        if (
            os.environ.get(ENABLE) != "true"
            or configured_upbit_account_ref() != account
            or (submit and (await journal.killed() or now().date() > END))
        ):
            raise PreSendFreshnessError(("pilot_fence_closed",))

    for claim in claims:
        key = claim["key"]
        if key in terminals:
            continue
        if key not in send_times:
            return await record(
                "terminal",
                key=key,
                signal_id=claim["signal_id"],
                state="not_sent",
                quantity="0",
            )
        try:
            await fence(submit=False)
            found = await fetch_order_by_identifier(key)
            order = await fetch_order_detail(found["uuid"])
            if found["uuid"] != order["uuid"]:
                raise ValueError("order_uuid_mismatch")
            evidence = terminal_evidence(order, claim)
            if evidence is not None:
                sold = decimal(evidence["quantity"])
                if claim["side"] == "sell" and sold:
                    buy = next(
                        row
                        for row in claims
                        if row["side"] == "buy"
                        and row["signal_id"] == claim["signal_id"]
                    )
                    entry = terminals[buy["key"]]
                    daily, fee_uncertainty = pnl_by_kst_day(entry, [evidence])
                    evidence["realized_pnl_by_kst_day"] = daily
                    evidence["fee_uncertainty_by_kst_day"] = fee_uncertainty
                    evidence["realized_pnl"] = str(sum(daily.values(), Decimal(0)))
                return await record(
                    "terminal", key=key, signal_id=claim["signal_id"], **evidence
                )
            if not cancel_allowed(cancel_events[key], order["uuid"], now()) or (
                not await journal.killed()
                and now().date() <= END
                and now() - datetime.fromisoformat(send_times[key]) < REST
            ):
                return {"state": "awaiting_terminal", "key": key}

            attempt = uuid4().hex

            async def cancel_fence(
                key: str = key,
                signal_id: str = claim["signal_id"],
                order_uuid: str = order["uuid"],
                attempt_id: str = attempt,
            ) -> None:
                await fence(submit=False)
                await record(
                    "cancel_entered",
                    key=key,
                    signal_id=signal_id,
                    uuid=order_uuid,
                    attempt=attempt_id,
                )

            result = await cancel_order_impl(
                order["uuid"],
                symbol=claim["market"],
                market="crypto",
                pre_send_hook=cancel_fence,
            )
            return await record(
                "cancel_result",
                key=key,
                signal_id=claim["signal_id"],
                success=result.get("success") is True,
                uuid=order["uuid"],
                attempt=attempt,
                rejection="rate_limited"
                if (
                    result.get("success") is False
                    and result.get("order_id") == order["uuid"]
                    and result.get("upbit_cancel_rejection") == "rate_limited"
                )
                else None,
            )
        except Exception as exc:  # noqa: BLE001 - Unresolved claims stay reserved.
            return await record(
                "uncertain",
                key=key,
                signal_id=claim["signal_id"],
                stage="cancel_or_lookup",
                error_class=type(exc).__name__,
            )

    current = now()
    closed = await journal.killed() or current.date() > END
    used = sum(row["at"][:10] == current.date().isoformat() for row in claims)

    buys = [row for row in claims if row["side"] == "buy"]
    sell_by_signal = {
        row["signal_id"]: row
        for row in claims
        if row["side"] == "sell"
        and terminals[row["key"]]["state"] not in {"not_sent", "rejected"}
    }
    settled = {
        row["signal_id"]: row for row in events if row["kind"] == "handoff_settled"
    }

    async def handoff(buy: dict, quantity: Decimal, reason: str) -> dict:
        if not any(
            row["kind"] == "handoff" and row["signal_id"] == buy["signal_id"]
            for row in events
        ):
            await record(
                "handoff",
                signal_id=buy["signal_id"],
                market=buy["market"],
                account_ref=account,
                quantity=quantity,
                reason=reason,
            )
        return {"state": reason, "signal_id": buy["signal_id"]}

    def loss_today(fill: dict) -> Decimal:
        day = current.date().isoformat()
        daily = fill["realized_pnl_by_kst_day"]
        uncertainty = fill["fee_uncertainty_by_kst_day"]
        return max(
            Decimal(uncertainty.get(day, 0)) - Decimal(daily.get(day, 0)), Decimal(0)
        )

    realized_loss = Decimal(0)
    open_buy = None
    for buy in buys:
        fill = terminals[buy["key"]]
        quantity = decimal(fill["quantity"])
        if not quantity:
            continue
        sell = sell_by_signal.get(buy["signal_id"])
        exited = Decimal(0)
        if sell is not None:
            exit_fill = terminals[sell["key"]]
            exited = decimal(exit_fill["quantity"])
            if exited:
                realized_loss += loss_today(exit_fill)
        remaining = quantity - exited
        if buy["signal_id"] in settled:
            realized_loss += loss_today(settled[buy["signal_id"]])
            continue
        if not remaining:
            continue
        if sell is not None:
            return await handoff(buy, remaining, "exit_remainder_requires_operator")
        open_buy = buy

    if open_buy:
        prior_handoff = next(
            (
                row
                for row in events
                if row["kind"] == "handoff"
                and row["signal_id"] == open_buy["signal_id"]
            ),
            None,
        )
        if prior_handoff is not None:
            return {
                "state": prior_handoff["reason"],
                "signal_id": open_buy["signal_id"],
            }
        remaining = decimal(terminals[open_buy["key"]]["quantity"])
        if any(
            row.get("signal_id") == open_buy["signal_id"]
            and row.get("reason") == "exit_blocked_by_loss_guard"
            for row in events
        ):
            return await handoff(open_buy, remaining, "exit_blocked_by_loss_guard")
        if closed or ((current + REST).date() > END):
            return await handoff(
                open_buy, remaining, "exit_remainder_requires_operator"
            )
        if used >= DAY_ORDERS or realized_loss >= DAY_LOSS:
            return await handoff(
                open_buy, remaining, "exit_remainder_requires_operator"
            )
    if closed:
        return {"state": "closed"}
    if not open_buy and not entry_window_open(current):
        return {"state": "entry_window_closed"}
    if not open_buy and used > DAY_ORDERS - 2:
        return {"state": "order_cap"}
    if realized_loss >= DAY_LOSS:
        return {"state": "daily_loss_cap"}

    if not open_buy and plan_refusal is not None:
        return {"state": "level_plan_refused", "reason": plan_refusal}

    round_index = len(buys) + sum(
        row["kind"] == "decision"
        and row.get("reason") in {"no_inside_tick", "entry_blocked_by_buy_price_guard"}
        and row.get("side") == "buy"
        for row in events
    )
    side = "sell" if open_buy else "buy"
    market = (
        open_buy["market"]
        if open_buy
        else pick.symbol
        if pick is not None
        else MARKETS[(round_index // len(ARMS)) % len(MARKETS)]
    )
    plan_entry = pick is not None and not open_buy
    arm = open_buy["arm"] if open_buy else ARMS[round_index % len(ARMS)]
    signal = open_buy["signal_id"] if open_buy else uuid4().hex
    if (
        open_buy
        and current - datetime.fromisoformat(terminals[open_buy["key"]]["last_fill_at"])
        < HOLD
    ):
        return {"state": "holding", "signal_id": signal}

    async def verify_inventory(quantity: Decimal, price: Decimal) -> None:
        if open_buy:
            fill = terminals[open_buy["key"]]
            pilot_basis = (decimal(fill["funds"]) + decimal(fill["fee"])) / decimal(
                fill["quantity"]
            )
            if price < pilot_basis * Decimal("1.01"):
                raise ValueError("exit_blocked_by_loss_guard")
        pending = await fetch_pending_orders(market)
        if type(pending) is not list or pending:
            raise ValueError("open_orders_unproven")
        accounts = await fetch_my_coins()
        if not isinstance(accounts, list) or not any(
            row["currency"] == "KRW" for row in accounts
        ):
            raise ValueError("account_balances_unproven")
        for target in MARKETS:
            rows = [row for row in accounts if row["currency"] == target.split("-")[1]]
            expected = quantity if target == market and side == "sell" else Decimal(0)
            if not rows and not expected:
                continue
            if len(rows) != 1:
                raise ValueError("inventory_unproven")
            row = rows[0]
            balance = decimal(row["balance"])
            locked = decimal(row["locked"])
            if (expected and balance < expected) or (
                not expected and (balance or locked)
            ):
                raise ValueError("inventory_unproven")
            if expected and price < decimal(row["avg_buy_price"]) * Decimal("1.01"):
                raise ValueError("exit_blocked_by_loss_guard")

    book = await fetch_orderbook(market)
    if book.get("market") != market:
        return {"state": "book_unavailable"}
    receipt = now()
    if abs(receipt.timestamp() - int(book["timestamp"]) / 1000) > 5:
        return {"state": "stale_book"}
    if plan_entry:
        # hk 8442: the plan's own buy trigger (ask at or below the buy limit). Every
        # arm prices at or below the touch ask, so the order is then at or below
        # the plan limit too. Not met: nothing is written, the next run looks again.
        # As in the level-plan mock executor (hk 8211), a plan whose own levels are
        # broken (ask at or below invalidation, bid at or below stop) starts nothing.
        limit = pick.buy_limit_price
        touch = book["orderbook_units"][0]
        ask = decimal(touch["ask_price"])
        bid = decimal(touch["bid_price"])
        if pick.valid_until is None or now() >= pick.valid_until:
            return {"state": "level_plan_refused", "reason": "plan_expired"}
        if limit is None:
            return {"state": "plan_buy_limit_unknown", **pick.report()}
        if pick.invalidation_price is None or pick.stop_price is None:
            return {"state": "plan_levels_unknown", **pick.report()}
        if ask <= pick.invalidation_price:
            return {"state": "plan_invalidated", "ask": str(ask), **pick.report()}
        if bid <= pick.stop_price:
            return {
                "state": "plan_bid_at_or_below_stop",
                "bid": str(bid),
                **pick.report(),
            }
        if ask > limit:
            return {
                "state": "above_plan_buy_limit",
                "ask": str(ask),
                "buy_limit_price": str(limit),
                **pick.report(),
            }

    async def refuse_entry(**fields: Any) -> dict:
        # hk 8442: a plan that expired before the claim writes nothing, so a
        # refusal found after it expired is not journaled either.
        if plan_entry and plan_expired(pick):
            return {"state": "level_plan_refused", "reason": "plan_expired"}
        return await record("decision", **fields)

    price = price_for(arm, side, book)
    if price is None:
        return await refuse_entry(
            signal_id=signal,
            market=market,
            arm=arm,
            reason="no_inside_tick",
            side=side,
            book=book,
            receipt_at=receipt.isoformat(),
        )
    quantity = (
        decimal(terminals[open_buy["key"]]["quantity"])
        if open_buy
        else (min(ORDER_CAP - 1000, DAY_LOSS - realized_loss - 1000) / price).quantize(
            Decimal("0.00000001"), rounding=ROUND_DOWN
        )
    )
    notional = quantity * price
    if open_buy and notional < Decimal(5_000):
        return await handoff(open_buy, quantity, "dust_below_min_order")
    if open_buy and notional > ORDER_CAP:
        return await handoff(open_buy, quantity, "exit_above_order_cap")
    if not Decimal(5_000) <= notional <= min(ORDER_CAP, EXPOSURE_CAP):
        return await refuse_entry(signal_id=signal, reason="order_notional")
    try:
        await verify_inventory(quantity, price)
    except ValueError as exc:
        return await refuse_entry(
            signal_id=signal, market=market, arm=arm, reason=str(exc)
        )

    key = f"p1-{uuid4().hex}"
    args: dict[str, Any] = {
        "symbol": market,
        "side": side,
        "market": "crypto",
        "order_type": "limit",
        "quantity": float(quantity),
        "price": float(price),
        "reason": f"upbit_p1:{signal}",
        "thesis": "Pre-registered Upbit P1 execution-quality measurement",
        "strategy": "upbit_execution_pilot_p1",
        "client_order_id": key,
        "prevalidated_wire": PrevalidatedCryptoWire(
            price_krw=int(price), volume=quantity
        ),
    }

    def lower_refusal(response: dict, fallback: str) -> str:
        message = response.get("error")
        if (
            side == "sell"
            and isinstance(message, str)
            and "(avg_buy_price * 1.01 =" in message
        ):
            return "exit_blocked_by_loss_guard"
        return fallback

    preview = await _place_order_impl(**args, dry_run=True)
    approval = preview.get("approval_hash")
    if not isinstance(approval, str) or not approval:
        message = preview.get("error")
        prefix = (
            f"Order preview failed: Buy price {float(price)} exceeds current price "
        )
        if side == "buy" and isinstance(message, str) and message.startswith(prefix):
            try:
                last_trade = decimal(message.removeprefix(prefix))
            except (InvalidOperation, ValueError):
                last_trade = Decimal(0)
            if 0 < last_trade < price:
                return await refuse_entry(
                    signal_id=signal,
                    side=side,
                    market=market,
                    arm=arm,
                    reason="entry_blocked_by_buy_price_guard",
                    price=price,
                    guard_current_price=last_trade,
                    book=book,
                    receipt_at=receipt.isoformat(),
                )
        return await refuse_entry(
            signal_id=signal,
            reason=lower_refusal(preview, "approval_preview_refused"),
        )
    await fence(submit=True)
    if plan_entry and plan_expired(pick):
        # hk 8442: the plan expired during the reads above; no claim is written.
        return {"state": "level_plan_refused", "reason": "plan_expired"}
    plan_fields: dict[str, Any] = (
        {
            **pick.claim_tag(),
            "level_plan_buy_limit_price": str(pick.buy_limit_price),
        }
        if plan_entry
        else {}
    )
    await record(
        "claim",
        key=key,
        signal_id=signal,
        account_ref=account,
        market=market,
        arm=arm,
        side=side,
        price=price,
        quantity=quantity,
        book=book,
        receipt_at=receipt.isoformat(),
        **plan_fields,
    )
    entered_at: datetime | None = None
    refusal = "lower_order_guard"
    # hk 8442: set when the plan expired while the send marker was committing.
    # The hook then raises before returning, so the transport never starts (B29).
    aborted_after_marker = False
    aborted_event: dict | None = None

    async def submit_fence() -> None:
        nonlocal entered_at, refusal, aborted_after_marker, aborted_event
        try:
            await verify_inventory(quantity, price)
        except ValueError as exc:
            refusal = str(exc)
            raise PreSendFreshnessError(("pilot_inventory_or_price",)) from None
        await fence(submit=True)
        if plan_entry and plan_expired(pick):
            # hk 8442: the plan expired between its read and this send.
            refusal = "plan_expired"
            raise PreSendFreshnessError(("pilot_plan_expired",))
        if (
            entered_at is not None
            or now().date() != current.date()
            or now() - receipt > timedelta(seconds=10)
            or (side == "buy" and not entry_window_open(now()))
        ):
            raise PreSendFreshnessError(("pilot_send_fence_closed",))
        await record("send_entered", key=key, signal_id=signal)
        if plan_entry and plan_expired(pick):
            aborted_after_marker = True
            # Persist the no-send terminal here, at the transport fence, before
            # unwinding into the order layer's own cleanup awaits.
            aborted_event = await settle_abort_terminal()
            raise PreSendFreshnessError(("pilot_plan_expired",))
        entered_at = now()

    async def settle_abort_terminal() -> dict | None:
        """Write the no-send terminal and let it settle even under cancellation.

        The whole sequence (append, read-back, one retry) runs as one shielded
        task bounded by :data:`ABORT_SETTLE_DEADLINE`; a cancellation that arrives
        meanwhile waits for it to finish or time out (under the runner lock) and is
        then re-raised. If it cannot be proven by then, the leg stays reserved
        (never sent, never resent) and is logged.
        """

        async def sequence() -> dict | None:
            for attempt in range(2):
                try:
                    return await record_aborted_after_marker()
                except Exception:  # noqa: BLE001 - read back, then retry once.
                    logger.warning(
                        "upbit_p1_abort_terminal_failed key=%s attempt=%d",
                        key,
                        attempt + 1,
                    )
                # Idempotent: a write that committed before its error is reused.
                try:
                    for row in await journal.events():
                        if row.get("kind") == "terminal" and row.get("key") == key:
                            return row
                except Exception:  # noqa: BLE001 - an unreadable journal is retried.
                    pass
            return None

        async def bounded() -> dict | None:
            try:
                return await asyncio.wait_for(
                    sequence(), ABORT_SETTLE_DEADLINE.total_seconds()
                )
            except TimeoutError:
                # Not proven by the deadline: the leg stays reserved (never sent,
                # never resent) and the runner lock is released.
                logger.warning("upbit_p1_abort_terminal_deadline key=%s", key)
                return None

        task = asyncio.ensure_future(bounded())
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                cancelled = True
        if cancelled:
            raise asyncio.CancelledError
        return None if task.cancelled() else task.result()

    def aborted_outcome() -> dict:
        # hk 8442: return the proven terminal. If settlement could not prove one,
        # never append again (that could hold the runner lock, or be refused after
        # a hidden commit): the leg stays reserved, never sent and never resent.
        if aborted_event is not None:
            return aborted_event
        logger.warning("upbit_p1_abort_terminal_unproven key=%s", key)
        return {
            "state": "abort_terminal_unproven",
            "key": key,
            "reason": "plan_expired",
        }

    async def record_aborted_after_marker() -> dict:
        return await record(
            "terminal",
            key=key,
            signal_id=signal,
            state=ABORTED_AFTER_MARKER,
            quantity="0",
            reason="plan_expired",
        )

    try:
        result = await _place_order_impl(
            **args, dry_run=False, approval_hash=approval, pre_send_hook=submit_fence
        )
        if aborted_after_marker:
            return aborted_outcome()
        if entered_at is None:
            return await record(
                "terminal",
                key=key,
                signal_id=signal,
                state="not_sent",
                quantity="0",
                reason=lower_refusal(result, refusal),
            )
        expected = (
            "insufficient_funds_bid" if side == "buy" else "insufficient_funds_ask"
        )
        if result.get("upbit_create_rejection") == expected:
            return await record(
                "terminal",
                key=key,
                signal_id=signal,
                state="rejected",
                quantity="0",
                reason=expected,
            )
        await record(
            "submitted" if result.get("broker_status") == "accepted" else "uncertain",
            key=key,
            signal_id=signal,
        )
    except Exception as exc:  # noqa: BLE001 - The committed claim prevents retry.
        if aborted_after_marker:
            return aborted_outcome()
        if entered_at is None:
            return await record(
                "terminal",
                key=key,
                signal_id=signal,
                state="not_sent",
                quantity="0",
                reason=refusal,
            )
        return await record(
            "uncertain", key=key, signal_id=signal, error_class=type(exc).__name__
        )

    await asyncio.sleep(max(0.0, (entered_at + REST - now()).total_seconds()))
    return await _run_once(
        journal,
        lock,
        account=account,
        confirm=confirm,
        pick=pick,
        plan_refusal=plan_refusal,
    )


async def settle_handoff(
    journal: Journal, *, account: str, signal: str, proposal_id
) -> dict:
    """Read approved-card and broker evidence. This command cannot place an order."""
    from uuid import UUID

    from app.core.symbol import to_upbit_symbol
    from app.services.brokers.upbit.orders import fetch_order_detail
    from app.services.strategy_sleeves.account_binding import (
        configured_upbit_account_ref,
    )

    async with journal.runner_lock() as lock:
        events = await journal.events()
        existing = next(
            (
                row
                for row in events
                if row["kind"] == "handoff_settled" and row["signal_id"] == signal
            ),
            None,
        )
        handoff = next(
            (
                row
                for row in events
                if row["kind"] == "handoff" and row["signal_id"] == signal
            ),
            None,
        )
        if not account or handoff is None or handoff["account_ref"] != account:
            return {"state": "handoff_not_bound"}
        if existing is not None:
            return existing
        handoff_at = datetime.fromisoformat(handoff["at"])
        rungs = await journal.approved_exit_rungs(
            proposal_id, thesis=f"upbit_p1_handoff:{signal}"
        )
        target = decimal(handoff["quantity"])
        if not rungs or sum(decimal(rung["quantity"]) for rung in rungs) != target:
            return {"state": "card_evidence_unproven"}
        used = {row.get("uuid") for row in events if row["kind"] == "terminal"}
        for row in events:
            if row["kind"] == "handoff_settled":
                used.update(row["order_uuids"])
        proofs = []
        for rung in rungs:
            order_id = rung["broker_order_id"]
            if (
                not order_id
                or order_id in used
                or rung["approved_at"] < handoff_at
                or to_upbit_symbol(rung["symbol"]) != handoff["market"]
                or rung["order_type"] not in {"limit", "market"}
                or configured_upbit_account_ref() != account
            ):
                return {"state": "card_evidence_unproven"}
            UUID(order_id)
            order = await fetch_order_detail(order_id)
            if order["uuid"] != order_id:
                return {"state": "card_evidence_unproven"}
            proof = terminal_evidence(
                order,
                {
                    "key": order.get("identifier"),
                    "market": handoff["market"],
                    "side": "sell",
                    "price": rung["limit_price"],
                    "quantity": rung["quantity"],
                    "order_type": rung["order_type"],
                },
            )
            if proof is None or any(
                datetime.fromisoformat(trade["created_at"]) < rung["approved_at"]
                for trade in proof["trades"]
            ):
                return {"state": "card_evidence_unproven"}
            used.add(order_id)
            proofs.append(proof)
        if sum(decimal(proof["quantity"]) for proof in proofs) != target:
            return {"state": "card_fill_incomplete"}
        buy = next(
            row
            for row in events
            if row["kind"] == "claim"
            and row["signal_id"] == signal
            and row["side"] == "buy"
        )
        entry = next(
            row
            for row in events
            if row["kind"] == "terminal" and row["key"] == buy["key"]
        )
        daily, fee_uncertainty = pnl_by_kst_day(entry, proofs)
        funds = sum((decimal(proof["funds"]) for proof in proofs), Decimal(0))
        fee = sum((decimal(proof["fee"]) for proof in proofs), Decimal(0))
        await lock.execute(text("SELECT 1"))
        if configured_upbit_account_ref() != account:
            return {"state": "account_mismatch"}
        return await journal.append(
            "handoff_settled",
            at=now(),
            signal_id=signal,
            account_ref=account,
            proposal_id=str(proposal_id),
            quantity=target,
            funds=funds,
            fee=fee,
            realized_pnl=sum(daily.values(), Decimal(0)),
            realized_pnl_by_kst_day=daily,
            fee_uncertainty_by_kst_day=fee_uncertainty,
            orders=proofs,
            order_uuids=[proof["uuid"] for proof in proofs],
            trades=[trade for proof in proofs for trade in proof["trades"]],
        )
