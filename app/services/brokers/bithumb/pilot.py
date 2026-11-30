"""Manual Bithumb pilot lifecycle and conservative KST loss accounting."""

import asyncio
import json
import time
from collections.abc import Mapping
from datetime import datetime
from decimal import ROUND_CEILING, Decimal, localcontext
from typing import Any
from uuid import uuid4

import httpx
from websockets.asyncio.client import ClientConnection
from websockets.exceptions import WebSocketException

from app.services.pilot_safety.alerts import alert as _alert

from .pilot_client import REST, SUBMIT_PATH, PilotClient
from .pilot_journal import PilotJournal
from .pilot_policy import (
    CORE_MARKETS,
    KST,
    MAX_DAILY_LOSS_KRW,
    MAX_DAILY_ORDERS,
    OrderIntent,
    PilotRejected,
    authorize,
    decimal_amount,
)

_QUERY_ATTEMPTS = 8
_SMALL_EXEC_OBSERVATION_SECONDS = 2
_BROKER_ERRORS = (httpx.HTTPError, PilotRejected, ValueError, TimeoutError)


def _object(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise PilotRejected("invalid_broker_response")
    return value


def _balance(accounts: object, currency: str) -> dict[str, Any]:
    if not isinstance(accounts, list):
        raise PilotRejected("invalid_accounts")
    matches = [
        row for raw in accounts if (row := _object(raw)).get("currency") == currency
    ]
    if len(matches) > 1:
        raise PilotRejected("ambiguous_balance")
    return matches[0] if matches else {}


def _pending(events: list[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    terminal = {row["claim"] for row in events if row["kind"] == "terminal"}
    return [
        row for row in events if row["kind"] == "claim" and row["claim"] not in terminal
    ]


def _identity(value: object, claim: str, *, id_field: str) -> dict[str, Any]:
    row = _object(value)
    order_id = row.get(id_field)
    if (
        row.get("client_order_id") != claim
        or not isinstance(order_id, str)
        or not 1 <= len(order_id) <= 100
    ):
        raise PilotRejected("unbound_order_evidence")
    return row


def _shape(row: Mapping[str, Any], started: float) -> dict[str, Any]:
    return {
        "elapsed_ms": round((time.monotonic() - started) * 1000),
        "fields": sorted(row),
    }


def _definitive_submit_rejection(exc: Exception, claim: str, side: str) -> str | None:
    if not isinstance(exc, httpx.HTTPStatusError):
        return None
    request = exc.request
    if request.method != "POST" or request.url != httpx.URL(REST + SUBMIT_PATH):
        return None
    try:
        if _object(json.loads(request.content)).get("client_order_id") != claim:
            return None
        code = _object(_object(exc.response.json()).get("error")).get("name")
    except ValueError:
        return None
    # Approved pairs from consult-7392-b147edf6 and Bithumb's error catalog.
    status = exc.response.status_code
    if status == 400 and code in (
        "invalid_price",
        f"invalid_price_{side}",
        f"under_price_limit_{side}",
    ):
        return code
    if status == 401 and code == "out_of_scope":
        return code
    return None


def _realized_loss_by_day(
    row: Mapping[str, Any],
    details: Mapping[str, Any],
    quantity: Decimal,
    funds: Decimal,
    fee: Decimal,
) -> dict[str, Decimal]:
    if not quantity:
        if funds or fee or row.get("trades") or row.get("trades_count", 0) != 0:
            raise PilotRejected("inconsistent_fill_totals")
        return {}
    trades = row.get("trades")
    if (
        not isinstance(trades, list)
        or type(row.get("trades_count")) is not int
        or len(trades) != row["trades_count"]
    ):
        raise PilotRejected("incomplete_fill_evidence")
    with localcontext() as context:
        context.prec = 110
        by_day: dict[str, tuple[Decimal, Decimal]] = {}
        trade_ids = set()
        for raw in trades:
            trade = _object(raw)
            trade_id = trade.get("uuid")
            timestamp = trade.get("created_at")
            if (
                not isinstance(trade_id, str)
                or not trade_id
                or trade_id in trade_ids
                or not isinstance(timestamp, str)
            ):
                raise PilotRejected("invalid_fill_evidence")
            trade_ids.add(trade_id)
            executed = datetime.fromisoformat(timestamp)
            if executed.tzinfo is None:
                raise PilotRejected("missing_fill_timezone")
            day = executed.astimezone(KST).date().isoformat()
            volume = decimal_amount(trade.get("volume"))
            proceeds = decimal_amount(trade.get("funds"))
            if not volume or not proceeds:
                raise PilotRejected("invalid_fill_evidence")
            volume_so_far, proceeds_so_far = by_day.get(day, (Decimal(0), Decimal(0)))
            by_day[day] = volume_so_far + volume, proceeds_so_far + proceeds
        if (
            sum(t[0] for t in by_day.values()) != quantity
            or sum(t[1] for t in by_day.values()) != funds
        ):
            raise PilotRejected("incomplete_fill_evidence")
        basis = decimal_amount(details["basis"])
        losses = {}
        for day, (volume, proceeds) in by_day.items():
            share = (fee * proceeds / funds).quantize(
                Decimal("1e-18"), rounding=ROUND_CEILING
            )
            charge = (
                max(Decimal(0), basis * volume + share - proceeds)
                if details["side"] == "ask"
                else share
            )
            losses[day] = charge.quantize(Decimal("1e-18"), rounding=ROUND_CEILING)
        return losses


class Pilot:
    def __init__(
        self, journal: PilotJournal, client: PilotClient, enabled: str
    ) -> None:
        self.journal = journal
        self.client = client
        self.enabled = enabled

    async def _observe(
        self, claim: str, details: Mapping[str, Any], started: float
    ) -> bool:
        row = _identity(await self.client.query(claim), claim, id_field="uuid")
        if (
            row.get("market") != details["market"]
            or row.get("side") != details["side"]
            or ("order_id" in details and row["uuid"] != details["order_id"])
        ):
            raise PilotRejected("unbound_order_evidence")
        state = row.get("state")
        if state not in {"wait", "done", "cancel"}:
            raise PilotRejected("unknown_order_state")
        quantity = decimal_amount(row.get("executed_volume"))
        if quantity > decimal_amount(details["quantity"]) or (
            state == "done" and not quantity
        ):
            raise PilotRejected("invalid_executed_volume")
        fee = decimal_amount(row.get("paid_fee"))
        funds = decimal_amount(row.get("executed_funds", "0" if not quantity else None))
        if quantity and not funds:
            raise PilotRejected("missing_fill_funds")
        observation = {
            **_shape(row, started),
            "order_id": row["uuid"],
            "state": state,
            "executed_quantity": str(quantity),
            "executed_funds": str(funds),
            "paid_fee": str(fee),
            "outcome": "filled_before_cancel"
            if quantity and details["probe"]
            else state,
        }
        await self.journal.append("query", claim, observation)
        if state == "wait":
            return False
        losses = _realized_loss_by_day(row, details, quantity, funds, fee)
        await self.journal.append(
            "terminal",
            claim,
            {
                **observation,
                "loss_by_kst_day": {day: str(loss) for day, loss in losses.items()},
            },
        )
        if quantity:
            _alert(
                "fill",
                f"bithumb pilot {details['market']} {details['side']} "
                f"terminal {state} qty {quantity}",
                event_key=f"p5-fill:{claim}",
                fields={
                    "market": details["market"],
                    "side": details["side"],
                    "state": state,
                    "quantity": str(quantity),
                },
            )
        return True

    async def _poll(
        self, claim: str, details: Mapping[str, Any], started: float
    ) -> bool:
        for attempt in range(_QUERY_ATTEMPTS):
            if attempt:
                await asyncio.sleep(1)
            try:
                if await self._observe(claim, details, started):
                    return True
            except _BROKER_ERRORS:
                continue
        return False

    async def recover(self) -> list[dict[str, Any]]:
        outcomes = []
        events = await self.journal.events()
        order_ids = {
            row["claim"]: row["details"]["order_id"]
            for row in events
            if row["kind"] == "ack"
        }
        for row in _pending(events):
            claim = row["claim"]
            details = dict(row["details"])
            if claim in order_ids:
                details["order_id"] = order_ids[claim]
            terminal = await self._poll(claim, details, time.monotonic())
            outcomes.append({"claim": row["claim"], "terminal": terminal})
        return outcomes

    async def _stream_events(
        self,
        socket: ClientConnection,
        claim: str,
        started: float,
        intent: OrderIntent,
        observations: asyncio.Queue[dict[str, Any]],
    ) -> None:
        try:
            for _ in range(128):
                data = _object(json.loads(await socket.recv(), parse_float=Decimal))
                if (
                    data.get("type") != "myOrder"
                    or data.get("client_order_id") != claim
                    or data.get("code") != intent.market
                    or data.get("side") != ("buy" if intent.side == "bid" else "sell")
                ):
                    continue
                state = data.get("state")
                if state not in ("wait", "trade", "done", "cancel"):
                    continue
                event = {**_shape(data, started), "state": state}
                for key in ("order_id", "trade_id"):
                    value = data.get(key)
                    if isinstance(value, str) and 1 <= len(value) <= 100:
                        event[key] = value
                for key in ("timestamp", "trade_timestamp"):
                    value = data.get(key)
                    if type(value) is int and value >= 0:
                        event[key] = value
                for key in (
                    "executed_quantity",
                    "trade_quantity",
                    "trade_price",
                    "trade_amount",
                    "paid_fee",
                ):
                    if key in data and data[key] is not None:
                        value = data[key]
                        event[key] = str(
                            decimal_amount(str(value) if type(value) is int else value)
                        )
                if intent.probe and (
                    decimal_amount(event.get("executed_quantity", "0"))
                    or decimal_amount(event.get("trade_quantity", "0"))
                ):
                    event["outcome"] = "filled_before_cancel"
                observations.put_nowait(event)
                if state in ("done", "cancel"):
                    break
        except (WebSocketException, ValueError):
            pass

    async def _observe_small_exec(
        self, claim: str, observations: asyncio.Queue[dict[str, Any]]
    ) -> None:
        deadline = asyncio.get_running_loop().time() + _SMALL_EXEC_OBSERVATION_SECONDS
        while (remaining := deadline - asyncio.get_running_loop().time()) > 0:
            try:
                event = await asyncio.wait_for(observations.get(), timeout=remaining)
            except TimeoutError:
                break
            await self.journal.append("myOrder", claim, {"events": [event]})
            if event["state"] in ("done", "cancel"):
                break

    async def execute(self, intent: OrderIntent, *, confirm: bool) -> str:
        now = datetime.now(KST)
        authorize(self.enabled, confirm, now)
        notional = intent.validate()
        events = await self.journal.events()
        if any(row["kind"] == "kill" for row in events):
            raise PilotRejected("pilot_killed")
        if _pending(events):
            raise PilotRejected("unresolved_claim")
        # hk 7441 once-per-run global loss check. Runs for every intent so a
        # kill transition is persisted/alerted; only new entries are refused.
        if await self._global_kill_blocked() and intent.side == "bid":
            raise PilotRejected("global_loss_kill")
        today = [
            row
            for row in events
            if row["recorded_at"].astimezone(KST).date() == now.date()
        ]
        if sum(row["kind"] == "claim" for row in today) >= MAX_DAILY_ORDERS:
            raise PilotRejected("daily_order_limit")

        claim = str(uuid4())
        started = time.monotonic()
        async with self.client.stream(intent.market) as socket:
            observations: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
            stream = asyncio.create_task(
                self._stream_events(socket, claim, started, intent, observations)
            )
            try:
                await self._dispatch(
                    intent, notional, confirm, now, events, claim, started
                )
                if not intent.probe:
                    await self._observe_small_exec(claim, observations)
                return claim
            except PilotRejected as exc:
                if intent.side == "ask":
                    _alert(
                        "exit_refused",
                        "P5 exit refused",
                        event_key=claim,
                        fields={"reason": str(exc)},
                    )
                raise
            finally:
                stream.cancel()
                try:
                    await stream
                except asyncio.CancelledError:
                    pass
                if not observations.empty():
                    buffered = []
                    while not observations.empty():
                        buffered.append(observations.get_nowait())
                    await self.journal.append("myOrder", claim, {"events": buffered})

    async def _global_kill_blocked(self) -> bool:
        from app.services.pilot_safety import alerts, check

        try:
            result = await check.check_global_kill(
                getattr(self.journal, "session", None),
                pilot="p5",
                marks={},
                usd_krw=None,
                alert=alerts.alert,
            )
        except Exception:
            return True
        return result.blocked

    async def _dispatch(
        self,
        intent: OrderIntent,
        notional: Decimal,
        confirm: bool,
        now: datetime,
        events: list[Mapping[str, Any]],
        claim: str,
        started: float,
    ) -> None:
        quote_timestamp = None
        if intent.probe:
            book = await self.client.orderbook(intent.market)
            if not isinstance(book, list) or len(book) != 1:
                raise PilotRejected("missing_orderbook")
            market_book = _object(book[0])
            quote_timestamp = market_book.get("timestamp")
            units = market_book.get("orderbook_units")
            if (
                market_book.get("market") != intent.market
                or not isinstance(units, list)
                or not units
            ):
                raise PilotRejected("missing_orderbook")
            value = _object(units[0]).get("bid_price")
            if type(value) is int:
                value = str(value)
            intent.check_best_bid(decimal_amount(value))

        chance = _object(await self.client.chance(intent.market))
        rate = max(
            decimal_amount(chance.get(f"{intent.side}_fee")),
            decimal_amount(chance.get(f"maker_{intent.side}_fee")),
        )
        market = _object(chance.get("market"))
        if market.get("id") != intent.market or rate >= 1:
            raise PilotRejected("invalid_order_chance")
        minimum = decimal_amount(_object(market.get(intent.side)).get("min_total"))
        if notional < minimum:
            raise PilotRejected("below_exchange_minimum")
        accounts = await self.client.accounts()
        asset = _balance(accounts, intent.market.removeprefix("KRW-"))
        available = decimal_amount(asset.get("balance", "0"))
        locked = decimal_amount(asset.get("locked", "0"))
        if intent.market not in CORE_MARKETS and not (available or locked):
            raise PilotRejected("market_not_held")

        with localcontext() as context:
            context.prec = 110
            fees = notional * rate
            basis = Decimal(0)
            if intent.side == "ask":
                if (
                    intent.quantity > available
                    or asset.get("avg_buy_price_modified") is not False
                    or asset.get("unit_currency") != "KRW"
                ):
                    raise PilotRejected("sell_inventory_or_basis_unverified")
                basis = decimal_amount(asset.get("avg_buy_price"))
                if not basis:
                    raise PilotRejected("sell_inventory_or_basis_unverified")
            elif (
                decimal_amount(_balance(accounts, "KRW").get("balance", "0"))
                < notional + fees
            ):
                raise PilotRejected("insufficient_krw")
            loss = sum(
                (
                    decimal_amount(
                        row["details"]
                        .get("loss_by_kst_day", {})
                        .get(now.date().isoformat(), "0")
                    )
                    for row in events
                    if row["kind"] == "terminal"
                ),
                Decimal(0),
            )
            # Net sell proceeds increase with the execution price.
            reserved_loss = (
                max(Decimal(0), basis * intent.quantity - notional + fees)
                if intent.side == "ask"
                else fees
            )
            if loss >= MAX_DAILY_LOSS_KRW or loss + reserved_loss > MAX_DAILY_LOSS_KRW:
                raise PilotRejected("daily_loss_limit")

        details = {
            "market": intent.market,
            "side": intent.side,
            "quantity": str(intent.quantity),
            "price": str(intent.price),
            "probe": intent.probe,
            "basis": str(basis),
            "inventory_total_before": str(available + locked)
            if intent.side == "ask"
            else None,
            "notional": str(notional),
            "post_only": intent.post_only,
        }
        await self.journal.append("claim", claim, details)
        try:
            current = datetime.now(KST)
            authorize(self.enabled, confirm, current)
            if intent.probe and (
                type(quote_timestamp) is not int
                or not 0 <= int(current.timestamp() * 1000) - quote_timestamp <= 5000
            ):
                raise PilotRejected("stale_probe_orderbook")
            if now.date() != current.date():
                raise PilotRejected("kst_day_changed")
        except PilotRejected as exc:
            await self.journal.append(
                "terminal",
                claim,
                {"outcome": "not_sent", "reason": str(exc), "loss_charge": "0"},
            )
            raise
        try:
            ack = _identity(
                await self.client.submit(claim, intent), claim, id_field="order_id"
            )
        except _BROKER_ERRORS as exc:
            code = _definitive_submit_rejection(exc, claim, intent.side)
            if code is not None:
                await self.journal.append(
                    "terminal",
                    claim,
                    {"outcome": "rejected", "code": code, "loss_charge": "0"},
                )
                return
            await self.journal.append("submit_uncertain", claim, {})
            _alert(
                "unresolved_leg",
                f"bithumb pilot submit uncertain for {intent.market}",
                event_key=f"p5-unresolved:{claim}:submit_uncertain",
                fields={"claim": claim, "market": intent.market},
            )
            await self._poll(claim, details, started)
            return
        await self.journal.append(
            "ack", claim, {**_shape(ack, started), "order_id": ack["order_id"]}
        )
        if not intent.probe:
            return

        details["order_id"] = ack["order_id"]
        for attempt in range(_QUERY_ATTEMPTS):
            if attempt:
                await asyncio.sleep(1)
            try:
                if await self._observe(claim, details, started):
                    return
                break
            except _BROKER_ERRORS:
                continue
        else:
            await self.journal.append("query_uncertain", claim, {})
            _alert(
                "unresolved_leg",
                f"bithumb pilot probe query uncertain for {intent.market}",
                event_key=f"p5-unresolved:{claim}:query_uncertain",
                fields={"claim": claim, "market": intent.market},
            )
            raise PilotRejected("probe_query_uncertain")

        await self.journal.append("cancel_started", claim, {})
        try:
            reply = _identity(
                await self.client.cancel(claim), claim, id_field="order_id"
            )
        except _BROKER_ERRORS:
            await self.journal.append("cancel_uncertain", claim, {})
        else:
            if reply["order_id"] == details["order_id"]:
                await self.journal.append("cancel_ack", claim, _shape(reply, started))
            else:
                await self.journal.append("cancel_uncertain", claim, {})
        await self._poll(claim, details, started)
        return
