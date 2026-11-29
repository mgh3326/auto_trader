"""Manual, account-bound Upbit P1 execution-quality experiment."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
from datetime import date, datetime, timedelta
from decimal import ROUND_DOWN, Decimal
from pathlib import Path
from typing import Any
from uuid import uuid4
from zoneinfo import ZoneInfo

from app.core.upbit_tick import is_on_upbit_krw_tick, upbit_krw_tick

KST = ZoneInfo("Asia/Seoul")
MARKETS = ("KRW-BTC", "KRW-ETH")
ARMS = ("taker_now", "join_touch", "inside_tick")
ORDER_CAP = Decimal(50_000)
DAY_ORDERS = 40
DAY_LOSS = Decimal(50_000)
EXPOSURE_CAP = Decimal(1_000_000)
END = date(2026, 12, 31)
ENABLE = "UPBIT_EXECUTION_PILOT_ENABLED"
HOLD = timedelta(minutes=15)
REST = timedelta(seconds=60)


def assert_limits() -> None:
    if (ORDER_CAP, DAY_ORDERS, DAY_LOSS, EXPOSURE_CAP, END) != (
        50_000,
        40,
        50_000,
        1_000_000,
        date(2026, 12, 31),
    ):
        raise RuntimeError("pilot_limits_changed")


def now() -> datetime:
    return datetime.now(KST)


def decimal(value: Any) -> Decimal:
    number = Decimal(str(value))
    if not number.is_finite() or number < 0:
        raise ValueError("invalid_broker_number")
    return number


class Journal:
    """One authoritative journal on the enrolled host, with committed events."""

    def __init__(self, path: Path, *, initialize: bool = False):
        self.path = path
        if initialize:
            path.touch(mode=0o600, exist_ok=False)
        self.connection = sqlite3.connect(f"{path.as_uri()}?mode=rw", uri=True)
        self.connection.execute("PRAGMA synchronous=FULL")
        if initialize:
            with self.connection:
                self.connection.execute("CREATE TABLE events (body TEXT NOT NULL)")
                self.connection.execute(
                    "CREATE TRIGGER immutable_update BEFORE UPDATE ON events "
                    "BEGIN SELECT RAISE(ABORT, 'append only'); END"
                )
                self.connection.execute(
                    "CREATE TRIGGER immutable_delete BEFORE DELETE ON events "
                    "BEGIN SELECT RAISE(ABORT, 'append only'); END"
                )

    def close(self) -> None:
        self.connection.close()

    def append(self, kind: str, **fields: Any) -> dict:
        event = {"kind": kind, "at": now().isoformat(), **fields}
        with self.connection:
            self.connection.execute(
                "INSERT INTO events VALUES (?)", (json.dumps(event, default=str),)
            )
        return event

    def events(self) -> list[dict]:
        return [
            json.loads(row[0])
            for row in self.connection.execute("SELECT body FROM events ORDER BY rowid")
        ]

    def killed(self) -> bool:
        return any(event["kind"] == "kill" for event in self.events())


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
    if (
        order.get("identifier") != claim["key"]
        or order["market"] != claim["market"]
        or order["side"] != ("bid" if claim["side"] == "buy" else "ask")
        or order["ord_type"] != "limit"
        or decimal(order["price"]) != decimal(claim["price"])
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


async def run_once(journal: Journal, *, account: str, confirm: bool) -> dict:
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

    events = journal.events()
    if not events or events[0].get("account_ref") != account:
        return {"state": "account_mismatch"}
    claims = [event for event in events if event["kind"] == "claim"]
    if any(claim.get("account_ref") != account for claim in claims):
        return {"state": "account_mismatch"}
    terminals = {event["key"]: event for event in events if event["kind"] == "terminal"}
    send_times = {
        event["key"]: event["at"] for event in events if event["kind"] == "send_entered"
    }
    cancelled = {event["key"] for event in events if event["kind"] == "cancel_entered"}

    async def fence(*, submit: bool) -> None:
        if (
            os.environ.get(ENABLE) != "true"
            or configured_upbit_account_ref() != account
            or (submit and (journal.killed() or now().date() > END))
        ):
            raise PreSendFreshnessError(("pilot_fence_closed",))

    for claim in claims:
        key = claim["key"]
        if key in terminals:
            continue
        if key not in send_times:
            return journal.append(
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
                    cost = (
                        (decimal(entry["funds"]) + decimal(entry["fee"]))
                        * sold
                        / decimal(entry["quantity"])
                    )
                    proceeds = decimal(evidence["funds"]) - decimal(evidence["fee"])
                    evidence["realized_pnl"] = str(proceeds - cost)
                return journal.append(
                    "terminal", key=key, signal_id=claim["signal_id"], **evidence
                )
            if key in cancelled or (
                not journal.killed()
                and now().date() <= END
                and now() - datetime.fromisoformat(send_times[key]) < REST
            ):
                return {"state": "awaiting_terminal", "key": key}

            async def cancel_fence(
                key: str = key,
                signal_id: str = claim["signal_id"],
                order_uuid: str = order["uuid"],
            ) -> None:
                await fence(submit=False)
                journal.append(
                    "cancel_entered",
                    key=key,
                    signal_id=signal_id,
                    uuid=order_uuid,
                )

            result = await cancel_order_impl(
                order["uuid"],
                symbol=claim["market"],
                market="crypto",
                pre_send_hook=cancel_fence,
            )
            return journal.append(
                "cancel_result",
                key=key,
                signal_id=claim["signal_id"],
                success=result.get("success") is True,
                uuid=order["uuid"],
            )
        except Exception as exc:  # noqa: BLE001 - Unresolved claims stay reserved.
            return journal.append(
                "uncertain",
                key=key,
                signal_id=claim["signal_id"],
                stage="cancel_or_lookup",
                error_class=type(exc).__name__,
            )

    current = now()
    if journal.killed() or current.date() > END:
        return {"state": "closed"}
    if (
        sum(row["at"][:10] == current.date().isoformat() for row in claims)
        >= DAY_ORDERS
    ):
        return {"state": "order_cap"}

    buys = [row for row in claims if row["side"] == "buy"]
    sell_by_signal = {row["signal_id"]: row for row in claims if row["side"] == "sell"}
    realized_loss = Decimal(0)
    open_buy = None
    for buy in buys:
        fill = terminals[buy["key"]]
        quantity = decimal(fill["quantity"])
        if not quantity:
            continue
        sell = sell_by_signal.get(buy["signal_id"])
        if sell is None:
            open_buy = buy
            continue
        exit_fill = terminals[sell["key"]]
        exited = decimal(exit_fill["quantity"])
        if exited and any(
            datetime.fromisoformat(trade["created_at"]).astimezone(KST).date()
            == current.date()
            for trade in exit_fill["trades"]
        ):
            realized_loss += max(-Decimal(exit_fill["realized_pnl"]), Decimal(0))
        if exited != quantity:
            return {
                "state": "exit_remainder_requires_operator",
                "signal_id": buy["signal_id"],
            }
    if realized_loss >= DAY_LOSS:
        return {"state": "daily_loss_cap"}

    if open_buy and any(
        row.get("signal_id") == open_buy["signal_id"]
        and row.get("reason") == "exit_blocked_by_loss_guard"
        for row in events
    ):
        return {
            "state": "exit_blocked_by_loss_guard",
            "signal_id": open_buy["signal_id"],
        }

    round_index = len(buys) + sum(
        row["kind"] == "decision"
        and row.get("reason") == "no_inside_tick"
        and row.get("side") == "buy"
        for row in events
    )
    side = "sell" if open_buy else "buy"
    market = (
        open_buy["market"]
        if open_buy
        else MARKETS[(round_index // len(ARMS)) % len(MARKETS)]
    )
    arm = open_buy["arm"] if open_buy else ARMS[round_index % len(ARMS)]
    signal = open_buy["signal_id"] if open_buy else uuid4().hex
    if (
        open_buy
        and current - datetime.fromisoformat(terminals[open_buy["key"]]["last_fill_at"])
        < HOLD
    ):
        return {"state": "holding", "signal_id": signal}

    async def verify_inventory(quantity: Decimal, price: Decimal) -> None:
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
    price = price_for(arm, side, book)
    if price is None:
        return journal.append(
            "decision",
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
        else (min(Decimal(49_000), DAY_LOSS - realized_loss - 1000) / price).quantize(
            Decimal("0.00000001"), rounding=ROUND_DOWN
        )
    )
    if not Decimal(5_000) <= quantity * price <= min(ORDER_CAP, EXPOSURE_CAP):
        return journal.append("decision", signal_id=signal, reason="order_notional")
    try:
        await verify_inventory(quantity, price)
    except ValueError as exc:
        return journal.append(
            "decision", signal_id=signal, market=market, arm=arm, reason=str(exc)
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
        return journal.append(
            "decision",
            signal_id=signal,
            reason=lower_refusal(preview, "approval_preview_refused"),
        )
    await fence(submit=True)
    journal.append(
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
    )
    entered_at: datetime | None = None
    refusal = "lower_order_guard"

    async def submit_fence() -> None:
        nonlocal entered_at, refusal
        try:
            await verify_inventory(quantity, price)
        except ValueError as exc:
            refusal = str(exc)
            raise PreSendFreshnessError(("pilot_inventory_or_price",)) from None
        await fence(submit=True)
        if (
            entered_at is not None
            or now().date() != current.date()
            or now() - receipt > timedelta(seconds=10)
        ):
            raise PreSendFreshnessError(("pilot_send_fence_closed",))
        journal.append("send_entered", key=key, signal_id=signal)
        entered_at = now()

    try:
        result = await _place_order_impl(
            **args, dry_run=False, approval_hash=approval, pre_send_hook=submit_fence
        )
        if entered_at is None:
            return journal.append(
                "terminal",
                key=key,
                signal_id=signal,
                state="not_sent",
                quantity="0",
                reason=lower_refusal(result, refusal),
            )
        journal.append(
            "submitted" if result.get("broker_status") == "accepted" else "uncertain",
            key=key,
            signal_id=signal,
        )
    except Exception as exc:  # noqa: BLE001 - The committed claim prevents retry.
        if entered_at is None:
            return journal.append(
                "terminal",
                key=key,
                signal_id=signal,
                state="not_sent",
                quantity="0",
                reason=refusal,
            )
        return journal.append(
            "uncertain", key=key, signal_id=signal, error_class=type(exc).__name__
        )

    await asyncio.sleep(max(0.0, (entered_at + REST - now()).total_seconds()))
    return await run_once(journal, account=account, confirm=confirm)
