"""Manual, default-off Binance USD-M TREND-TSMOM pilot."""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import hashlib
import json
import os
import sys
import time
import uuid
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation
from typing import Any

import httpx
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from app.services.brokers.binance.trend.constants import (
    SEAL_HARD_STOP_FRACTION,
    SEAL_LOOKBACK_DAYS,
    SIGMA_STAR,
)
from app.services.brokers.binance.trend.sizing import floor_to_step
from app.services.brokers.binance.trend.strategy import (
    FOUR_HOUR_MS,
    TrendBar4h,
    momentum_sign,
    realized_vol_annual,
    required_close_times,
)
from app.services.brokers.binance.usdm_live_pilot.config import (
    INCOME_START,
    PilotSettings,
)
from app.services.brokers.binance.usdm_live_pilot.journal import Journal, open_journal
from app.services.brokers.binance.usdm_live_pilot.readiness import (
    LEVERAGE,
    UNIVERSE,
    OrderNotSent,
    OrderRejected,
    ReadinessClient,
    ReadinessError,
)
from app.services.brokers.binance.usdm_live_pilot.receipts import Receipts, claim_digest
from app.services.pilot_safety.alerts import alert, finish_alerts
from app.services.pilot_safety.check import check_global_kill

ENTRY_CAP = Decimal("120")
BUFFER = Decimal("1.02")
FILL_HALT = Decimal("126")
DAILY_LOSS = Decimal("100")
PRICE_BOUND = Decimal("0.002")
MAX_POSITIONS = 4
EXPIRY = dt.datetime(2027, 1, 1, tzinfo=dt.UTC)
ORDER = "/fapi/v1/order"


def assert_limits_locked() -> None:
    if (
        (ENTRY_CAP, BUFFER, FILL_HALT, DAILY_LOSS, MAX_POSITIONS, LEVERAGE)
        != (120, Decimal("1.02"), 126, 100, 4, 1)
        or UNIVERSE != {"BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT"}
        or EXPIRY != dt.datetime(2027, 1, 1, tzinfo=dt.UTC)
    ):
        raise ReadinessError("pilot_limits_changed")


def decimal(value: object) -> Decimal:
    if not isinstance(value, str):
        raise ReadinessError("invalid_decimal")
    result = Decimal(value)
    if not result.is_finite():
        raise ReadinessError("invalid_decimal")
    return result


def entry_target(sigma: Decimal) -> Decimal:
    # P4 sizes against its own locked cap; the TREND leg cap stays at 60.
    if not sigma.is_finite() or sigma <= 0:
        raise ReadinessError("invalid_volatility")
    return ENTRY_CAP * min(Decimal(1), SIGMA_STAR / sigma)


def size_entry(target: Decimal, price: Decimal, step: Decimal) -> Decimal:
    return floor_to_step(min(target, ENTRY_CAP / BUFFER) / price, step)


async def read(
    client: ReadinessClient, path: str, *, signed: bool = True, **fields: str
) -> Any:
    return await client.request(f"/fapi/{path}", fields=fields, signed=signed)


def ioc_limit(
    side: str,
    reference: Decimal,
    tick_size: Decimal,
    exchange_bound: Decimal | None = None,
) -> Decimal:
    if (
        reference <= 0
        or tick_size <= 0
        or (exchange_bound is not None and exchange_bound <= 0)
    ):
        raise ReadinessError("invalid_ioc_price")
    if side == "BUY":
        raw = reference * (1 + PRICE_BOUND)
        if exchange_bound is not None:
            raw = min(raw, exchange_bound)
        rounding = ROUND_FLOOR
    else:
        raw = reference * (1 - PRICE_BOUND)
        if exchange_bound is not None:
            raw = max(raw, exchange_bound)
        rounding = ROUND_CEILING
    price = (raw / tick_size).to_integral_value(rounding=rounding) * tick_size
    if price <= 0:
        raise ReadinessError("invalid_ioc_price")
    return price


async def exchange_price_bound(
    client: ReadinessClient, symbol: str, side: str, filters: dict
) -> Decimal:
    mark = await read(client, "v1/premiumIndex", signed=False, symbol=symbol)
    if (
        not isinstance(mark, dict)
        or mark.get("symbol") != symbol
        or type(mark.get("time")) is not int
        or not 0 <= time.time_ns() // 1_000_000 - mark["time"] <= 2000
    ):
        raise ReadinessError("mark_price_invalid")
    try:
        price = decimal(mark["markPrice"])
        multipliers = filters["PERCENT_PRICE"]
        multiplier = decimal(
            multipliers["multiplierUp" if side == "BUY" else "multiplierDown"]
        )
    except (KeyError, TypeError, InvalidOperation):
        raise ReadinessError("price_band_invalid") from None
    if price <= 0 or multiplier <= 0:
        raise ReadinessError("price_band_invalid")
    return price * multiplier


async def execution_quote(
    client: ReadinessClient, symbol: str, side: str
) -> tuple[Decimal, int, float]:
    started = time.monotonic()
    quote = await read(client, "v1/ticker/bookTicker", signed=False, symbol=symbol)
    if (
        not isinstance(quote, dict)
        or quote.get("symbol") != symbol
        or type(quote.get("time")) is not int
        or not 0 <= time.time_ns() // 1_000_000 - quote["time"] <= 2000
    ):
        raise ReadinessError("order_quote_invalid")
    price = decimal(quote["askPrice"] if side == "BUY" else quote["bidPrice"])
    if price <= 0:
        raise ReadinessError("order_quote_invalid")
    return price, quote["time"], started


async def daily_income(client: ReadinessClient, now: dt.datetime) -> Decimal:
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return await _income_between(
        client, start, now, ("REALIZED_PNL", "COMMISSION", "FUNDING_FEE")
    )


async def _income_between(client, since, until, kinds) -> Decimal:
    start = int(since.timestamp() * 1000)
    end = int(until.timestamp() * 1000)
    total = Decimal(0)
    for kind in kinds:
        rows = await read(
            client,
            "v1/income",
            incomeType=kind,
            startTime=str(start),
            endTime=str(end),
            limit="1000",
        )
        if not isinstance(rows, list) or len(rows) >= 1000:
            raise ReadinessError("income_incomplete")
        seen: set[int] = set()
        for row in rows:
            if (
                row["incomeType"] != kind
                or row["asset"] != "USDT"
                or type(row["tranId"]) is not int
                or row["tranId"] in seen
                or type(row["time"]) is not int
                or not start <= row["time"] <= end
            ):
                raise ReadinessError("income_invalid")
            seen.add(row["tranId"])
            total += decimal(row["income"])
    return total


async def _pilot_cost_evidence(client, now: dt.datetime, journal) -> dict:
    cursor = INCOME_START
    total = Decimal(0)
    complete = False
    try:
        if not dt.timedelta(0) <= now - cursor < dt.timedelta(days=366):
            raise ReadinessError("income_coverage_out_of_range")
        events = await journal.events()
        async with asyncio.timeout(15):
            while cursor <= now:
                next_day = cursor + dt.timedelta(days=1)
                day_end = next_day - dt.timedelta(milliseconds=1)
                end = min(now, day_end)
                key = f"income_day:{cursor.date().isoformat()}"
                cached = events.get(key) if end == day_end else None
                if cached is not None:
                    if (
                        cached["since"] != cursor.isoformat()
                        or cached["through"] != end.isoformat()
                    ):
                        raise ReadinessError("income_day_coverage_invalid")
                    day_cost = decimal(cached["net_cost"])
                else:
                    day_cost = await _income_between(
                        client, cursor, end, ("COMMISSION", "FUNDING_FEE")
                    )
                    if end == day_end:
                        if not await journal.append(
                            key,
                            "assessment",
                            {
                                "since": cursor.isoformat(),
                                "through": end.isoformat(),
                                "net_cost": str(day_cost),
                            },
                        ):
                            raise ReadinessError("income_day_not_committed")
                total += day_cost
                cursor = next_day
        complete = True
    except (
        ReadinessError,
        TimeoutError,
        httpx.HTTPError,
        KeyError,
        ValueError,
        InvalidOperation,
    ):
        complete = False
    return {
        "since": INCOME_START.isoformat(),
        "through": now.isoformat(),
        "net_cost": str(total) if complete else None,
    }


async def _capture_pilot_costs(client, journal, now: dt.datetime) -> bool:
    try:
        evidence = await _pilot_cost_evidence(client, now, journal)
        if not await journal.append(
            f"income:{now.isoformat()}", "assessment", evidence
        ):
            raise ReadinessError("income_snapshot_not_committed")
    except Exception:
        await journal.connection.rollback()
        await journal.check()
        return False
    return evidence["net_cost"] is not None


async def signal_bars(
    client: ReadinessClient, symbol: str, decision: int
) -> tuple[TrendBar4h, ...]:
    bars = []
    for close in required_close_times(decision, SEAL_LOOKBACK_DAYS):
        opened = close - FOUR_HOUR_MS
        rows = await read(
            client,
            "v1/klines",
            signed=False,
            symbol=symbol,
            interval="4h",
            startTime=str(opened),
            endTime=str(close - 1),
            limit="1",
        )
        if not isinstance(rows, list) or len(rows) > 1:
            raise ReadinessError("klines_invalid")
        if rows and rows[0][0] == opened and rows[0][6] == close - 1:
            row = rows[0]
            prices = [decimal(value) for value in row[1:5]]
            if min(prices) <= 0:
                raise ReadinessError("klines_invalid")
            bars.append(
                TrendBar4h(
                    ts=opened,
                    close_ts=close,
                    open=float(prices[0]),
                    high=float(prices[1]),
                    low=float(prices[2]),
                    close=float(prices[3]),
                    volume=float(decimal(row[5])),
                    is_segment_start=True,
                    close_text=row[4],
                )
            )
    return tuple(bars)


async def stop_touched(
    client: ReadinessClient,
    symbol: str,
    *,
    held: Decimal,
    entry: Decimal,
    entered: dt.datetime,
    now: dt.datetime,
    decision: int,
    bars: tuple[TrendBar4h, ...],
) -> bool:
    limit = entry * (
        1 - SEAL_HARD_STOP_FRACTION if held > 0 else 1 + SEAL_HARD_STOP_FRACTION
    )

    def crossed(price: Decimal) -> bool:
        return price <= limit if held > 0 else price >= limit

    if any(
        entered.timestamp() * 1000 < bar.close_ts <= decision
        and crossed(decimal(bar.close_text))
        for bar in bars
    ):
        return True
    start = int(entered.timestamp() // 60) * 60_000
    complete = True
    # Check the current executable quote independently from history coverage.
    try:
        quote = await read(client, "v1/ticker/bookTicker", signed=False, symbol=symbol)
        if (
            quote.get("symbol") != symbol
            or type(quote.get("time")) is not int
            or not 0 <= time.time_ns() // 1_000_000 - quote["time"] <= 2000
        ):
            raise ReadinessError("exit_quote_invalid")
        price = decimal(quote["bidPrice"] if held > 0 else quote["askPrice"])
        if price <= 0:
            raise ReadinessError("exit_quote_invalid")
        if crossed(price):
            return True
    except (
        ReadinessError,
        AttributeError,
        KeyError,
        TypeError,
        ValueError,
        InvalidOperation,
    ):
        complete = False

    def cutoff() -> int:
        return (
            max(int(now.timestamp() * 1000), time.time_ns() // 1_000_000)
            // 60_000
            * 60_000
        )

    async def scan_page(cursor: int, stop: int) -> tuple[bool, bool]:
        try:
            rows = await read(
                client,
                "v1/klines",
                signed=False,
                symbol=symbol,
                interval="1m",
                startTime=str(cursor),
                endTime=str(stop - 1),
                limit="500",
            )
            if not isinstance(rows, list):
                raise ReadinessError("stop_minutes_invalid")
            times = []
            for row in rows:
                opened = row[0]
                if (
                    type(opened) is not int
                    or opened % 60_000
                    or not cursor <= opened < stop
                ):
                    raise ReadinessError("stop_minutes_invalid")
                price = decimal(row[3] if held > 0 else row[2])
                if price <= 0:
                    raise ReadinessError("stop_minutes_invalid")
                times.append(opened)
                if crossed(price):
                    return True, True
            return False, times == list(range(cursor, stop, 60_000))
        except (
            ReadinessError,
            KeyError,
            IndexError,
            TypeError,
            ValueError,
            InvalidOperation,
        ):
            return False, False

    end = cutoff()
    # Scan newest first. Catch minutes closed during quote read and scanning.
    cursor_floor = start
    for _ in range(3):
        for stop in range(end, cursor_floor, -500 * 60_000):
            cursor = max(cursor_floor, stop - 500 * 60_000)
            touched, page_complete = await scan_page(cursor, stop)
            if touched:
                return True
            complete &= page_complete
        latest = cutoff()
        if latest == end:
            break
        cursor_floor, end = end, latest
    else:
        complete = False
    if not complete:
        raise ReadinessError("stop_assessment_incomplete")
    return False


def terminal_evidence(claim: dict, result: object) -> dict | None:
    if not isinstance(result, dict) or result.get("status") not in {
        "FILLED",
        "CANCELED",
        "EXPIRED",
        "EXPIRED_IN_MATCH",
        "REJECTED",
    }:
        return None
    qty = decimal(result["executedQty"])
    price = decimal(result["avgPrice"])
    notional = decimal(result["cumQuote"])
    if (
        result.get("symbol") != claim["symbol"]
        or result.get("clientOrderId") != claim["key"]
        or result.get("side") != claim["side"]
        or result.get("reduceOnly") is not claim["exit"]
        or result.get("positionSide") != "BOTH"
        or type(result.get("orderId")) is not int
        or type(result.get("updateTime")) is not int
        or result["updateTime"] <= 0
        or decimal(result["origQty"]) != decimal(claim["qty"])
        or not 0 <= qty <= decimal(claim["qty"])
        or (
            "limit_price" in claim
            and (
                result.get("type") != "LIMIT"
                or result.get("timeInForce") != "IOC"
                or decimal(result["price"]) != decimal(claim["limit_price"])
            )
        )
        or (qty > 0 and (price <= 0 or notional <= 0))
        or (qty == 0 and (result["status"] == "FILLED" or notional != 0))
    ):
        raise ReadinessError("order_evidence_mismatch")
    return {
        "qty": str(qty),
        "avg_price": str(price),
        "notional": str(notional),
        "overrun": not claim["exit"] and notional > FILL_HALT,
        "order_id": result["orderId"],
        "status": result["status"],
        "executedQty": result["executedQty"],
        "updateTime": result["updateTime"],
        "response_sha256": hashlib.sha256(
            json.dumps(result, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
    }


async def settle(client: ReadinessClient, journal: Journal, claim: dict) -> bool:
    try:
        result = await client.request(
            ORDER,
            fields={
                "symbol": claim["symbol"],
                "origClientOrderId": claim["key"],
            },
        )
    except ReadinessError:
        return False
    outcome = terminal_evidence(claim, result)
    if outcome is None:
        return False
    event_key = f"outcome:{claim['key']}"
    filled = decimal(outcome["qty"]) > 0
    if await journal.append(event_key, "outcome", outcome):
        if filled:
            alert(
                "fill",
                "P4 fill committed",
                event_key=event_key,
                fields={"symbol": claim["symbol"]},
            )
        if filled and isinstance(journal, Journal):
            await _capture_pilot_costs(client, journal, dt.datetime.now(dt.UTC))
        return True
    return (await journal.events()).get(event_key) == outcome


class DispatchLeaseLost(RuntimeError):
    def __init__(
        self, claim_key: str, refusal_reason: str = "journal_lease_lost_before_post"
    ) -> None:
        super().__init__("journal_lease_lost")
        self.claim_key = claim_key
        self.refusal_reason = refusal_reason


async def record_refusal(journal: Journal, key: str, reason: str) -> None:
    event_key = f"outcome:{key}"
    details = {"qty": "0", "notional": "0", "overrun": False, "reason": reason}
    if not await journal.append(event_key, "outcome", details):
        if (await journal.events()).get(event_key) != details:
            raise RuntimeError("refusal_outcome_not_committed")


async def send(
    client: ReadinessClient,
    journal: Journal,
    fingerprint: str,
    *,
    symbol: str,
    side: str,
    qty: Decimal,
    signal: str,
    exit_order: bool,
    quote_started: float | None = None,
    quote_time_ms: int | None = None,
    reference: Decimal | None = None,
    entry_key: str | None = None,
    limit_price: Decimal | None = None,
    receipts: Receipts | None = None,
) -> bool:
    await journal.check()
    if not exit_order and (
        reference is None
        or qty * reference > ENTRY_CAP / BUFFER
        or quote_started is None
        or quote_time_ms is None
        or dt.datetime.now(dt.UTC) >= EXPIRY
    ):
        raise ReadinessError("entry_envelope_changed")
    key = "p4-" + hashlib.sha256(f"{fingerprint}:{signal}".encode()).hexdigest()[:30]
    claim = {
        "key": key,
        "signal_id": signal,
        "symbol": symbol,
        "side": side,
        "qty": str(qty),
        "exit": exit_order,
        "time": dt.datetime.now(dt.UTC).isoformat(),
        "reference": str(reference) if reference is not None else None,
    }
    if entry_key is not None:
        claim["entry_key"] = entry_key
    if limit_price is not None:
        claim["limit_price"] = str(limit_price)
    if receipts is not None:
        if (
            limit_price is None
            or reference is None
            or quote_started is None
            or quote_time_ms is None
            or limit_price <= 0
            or (side == "BUY" and limit_price > reference * (1 + PRICE_BOUND))
            or (side == "SELL" and limit_price < reference * (1 - PRICE_BOUND))
            or (not exit_order and qty * limit_price > ENTRY_CAP)
        ):
            raise ReadinessError("ioc_envelope_changed")
        claim["phase"] = "reserved"
    if not await journal.append(f"claim:{key}", "claim", claim):
        return False
    fields = {
        "symbol": symbol,
        "side": side,
        "type": "LIMIT",
        "timeInForce": "IOC",
        "price": format(limit_price if limit_price is not None else reference, "f")
        if limit_price is not None or reference is not None
        else "0",
        "positionSide": "BOTH",
        "quantity": format(qty, "f"),
        "newClientOrderId": key,
        "reduceOnly": "true" if exit_order else "false",
    }
    try:
        await journal.check()
        if receipts is not None:
            if not await journal.append(
                f"dispatch:{key}", "dispatch", {"claim_key": key}
            ):
                raise RuntimeError("dispatch_marker_unavailable")
            await journal.check()
    except (SQLAlchemyError, OSError, RuntimeError) as exc:
        if receipts is not None:
            receipts.save(claim, "journal_lease_lost_before_post")
        raise DispatchLeaseLost(key) from exc
    try:
        await client.request(
            ORDER,
            fields=fields,
            confirm=True,
            quote_started=quote_started,
            quote_time_ms=quote_time_ms,
            entry_deadline_ms=int(EXPIRY.timestamp() * 1000)
            if not exit_order
            else None,
        )
    except (OrderNotSent, OrderRejected) as exc:
        receipt_saved = False
        if receipts is not None:
            try:
                receipts.save(claim, str(exc))
                receipt_saved = True
            except OSError:
                # The still-authoritative journal can retain proven evidence
                # even if the independent disk receipt could not be written.
                pass
        try:
            await journal.check()
            await record_refusal(journal, key, str(exc))
        except (SQLAlchemyError, OSError, RuntimeError) as journal_error:
            if receipts is not None and not receipt_saved:
                raise ReadinessError(
                    f"refusal_evidence_unavailable:{key}"
                ) from journal_error
            raise DispatchLeaseLost(key, str(exc)) from journal_error
        if receipts is not None and receipt_saved:
            receipts.retire(key)
        return isinstance(exc, OrderRejected)
    except ReadinessError:
        pass
    await settle(client, journal, claim)
    return True


async def import_receipts(journal: Journal, receipts: Receipts) -> dict[str, str]:
    issues: dict[str, str] = {}
    events = await journal.events()
    for key in receipts.keys():
        try:
            payload = receipts.read(key)
        except (OSError, RuntimeError, ValueError, TypeError):
            issues[key] = "invalid_refusal_receipt"
            continue
        claim = events.get(f"claim:{key}")
        if claim is None or claim_digest(claim) != payload.get("claim_digest"):
            issues[key] = "unbound_refusal_receipt"
            continue
        existing = events.get(f"outcome:{key}")
        if existing is not None and existing.get("reason") != payload["reason"]:
            if not (
                existing.get("reason") == "reservation_never_dispatched"
                and f"dispatch:{key}" not in events
                and payload["reason"] == "journal_lease_lost_before_post"
            ):
                issues[key] = "conflicting_refusal_evidence"
                continue
        await journal.check()
        if existing is None:
            await record_refusal(journal, key, payload["reason"])
        try:
            receipts.retire(key)
        except OSError:
            issues[key] = "refusal_receipt_retire_failed"
    events = await journal.events()
    for event, claim in events.items():
        if not event.startswith("claim:") or claim.get("phase") != "reserved":
            continue
        key = claim["key"]
        if f"dispatch:{key}" not in events and f"outcome:{key}" not in events:
            await journal.check()
            await record_refusal(journal, key, "reservation_never_dispatched")
    return issues


async def import_and_report_receipts(journal: Journal, receipts: Receipts) -> None:
    issues = await import_receipts(journal, receipts)
    if issues:
        print(
            json.dumps({"refusal_receipt_issues": issues}, sort_keys=True),
            file=sys.stderr,
        )


def status(events: dict[str, dict]) -> dict:
    return {
        "killed": "kill" in events,
        "kill_pending_entries": [
            value["key"]
            for key, value in events.items()
            if "kill" in events
            and key.startswith("claim:")
            and not value["exit"]
            and f"outcome:{value['key']}" not in events
        ],
        "incomplete_assessments": [
            review for key, review in events.items() if key.startswith("assessment:")
        ],
        "uncertain": [
            v["key"]
            for k, v in events.items()
            if k.startswith("claim:") and f"outcome:{v['key']}" not in events
        ],
        "fill_overruns": {
            k.removeprefix("outcome:"): v["notional"]
            for k, v in events.items()
            if k.startswith("outcome:") and v["overrun"]
        },
    }


def holdings(events: dict[str, dict]) -> dict[str, tuple[Decimal, dict, dict]]:
    positions: dict[str, tuple[Decimal, dict, dict]] = {}
    claims = sorted(
        (v for k, v in events.items() if k.startswith("claim:")),
        key=lambda c: c["time"],
    )
    for claim in claims:
        outcome = events.get(f"outcome:{claim['key']}")
        if outcome is None or not decimal(outcome["qty"]):
            continue
        symbol = claim["symbol"]
        signed = decimal(outcome["qty"]) * (1 if claim["side"] == "BUY" else -1)
        if claim["exit"]:
            old, entry, evidence = positions[symbol]
            if old * signed >= 0 or abs(signed) > abs(old):
                raise ReadinessError("journal_exposure_mismatch")
            if old + signed:
                positions[symbol] = (old + signed, entry, evidence)
            else:
                del positions[symbol]
        elif symbol in positions:
            raise ReadinessError("journal_exposure_mismatch")
        else:
            positions[symbol] = (signed, claim, outcome)
    return positions


async def _global_entry_blocked(journal: Journal) -> bool:
    connection = getattr(journal, "connection", None)
    if connection is None:
        return False
    try:
        check = await check_global_kill(
            connection,
            pilot="p4",
            usd_krw=None,
            alert=alert,
            p4_fingerprint=journal.fingerprint,
        )
    except Exception:
        await connection.rollback()
        return True
    return check.blocked


async def run_pilot_once(
    client: ReadinessClient,
    journal: Journal,
    settings: PilotSettings,
    *,
    manage_only: bool,
    receipts: Receipts | None = None,
) -> None:
    fingerprint = settings.fingerprint
    prior_events = await journal.events()
    for key, claim in prior_events.items():
        if key.startswith("claim:") and f"outcome:{claim['key']}" not in prior_events:
            await settle(client, journal, claim)
    events = await journal.events()
    state = status(events)
    positions = holdings(events)
    if state["uncertain"]:
        alert("unresolved_leg", "P4 leg unresolved", event_key=str(state["uncertain"]))
        raise ReadinessError("unresolved_claims")
    orders: set[str] = set()
    for path in ("v1/openOrders", "v1/openAlgoOrders"):
        rows = await read(client, path)
        if not isinstance(rows, list) or any(
            not isinstance(row, dict)
            or not isinstance(row.get("symbol"), str)
            or not row["symbol"]
            for row in rows
        ):
            raise ReadinessError("open_orders_invalid")
        orders.update(row["symbol"] for row in rows)
    wire_positions = await read(client, "v3/positionRisk")
    if not isinstance(wire_positions, list):
        raise ReadinessError("positions_invalid")
    observed = {}
    seen_symbols: set[str] = set()
    for row in wire_positions:
        symbol = row["symbol"]
        qty = decimal(row["positionAmt"])
        if row["positionSide"] != "BOTH" or symbol in seen_symbols:
            raise ReadinessError("positions_invalid")
        seen_symbols.add(symbol)
        if qty:
            observed[symbol] = qty
    if observed != {symbol: position[0] for symbol, position in positions.items()}:
        alert(
            "exit_refused",
            "P4 broker exposure differs from journal",
            event_key="p4:exposure",
        )
        raise ReadinessError("broker_exposure_mismatch")

    info = await read(client, "v1/exchangeInfo", signed=False)
    now = dt.datetime.now(dt.UTC)
    decision = int(now.timestamp() * 1000) // FOUR_HOUR_MS * FOUR_HOUR_MS
    recovered_overrun = state["fill_overruns"] != status(prior_events)["fill_overruns"]

    def lot_filters(symbol: str) -> dict:
        (market,) = (row for row in info["symbols"] if row["symbol"] == symbol)
        return {row["filterType"]: row for row in market["filters"]}

    def mandatory_exit(position: tuple[Decimal, dict, dict]) -> bool:
        _, claim, _ = position
        entered = dt.datetime.fromisoformat(claim["time"])
        return (
            now >= EXPIRY
            or now - entered >= dt.timedelta(days=30)
            or f"exit_due:{claim['key']}" in events
        )

    attempts: dict[str, int] = {}
    for key, value in events.items():
        entry_key = value.get("entry_key")
        if key.startswith("claim:") and entry_key is not None:
            attempts[entry_key] = attempts.get(entry_key, 0) + 1

    incomplete: set[str] = set()
    assessment_id = uuid.uuid4().hex
    for symbol in sorted(
        positions,
        key=lambda value: (
            not mandatory_exit(positions[value]),
            attempts.get(positions[value][1]["key"], 0),
            value,
        ),
    ):
        held, claim, evidence = positions[symbol]
        side = "SELL" if held > 0 else "BUY"
        if symbol in orders:
            continue
        if not mandatory_exit(positions[symbol]):
            bars = ()
            trend = None
            try:
                bars = await signal_bars(client, symbol, decision)
                needed = required_close_times(decision, SEAL_LOOKBACK_DAYS)
                if not {decision, needed[0]} <= {bar.close_ts for bar in bars}:
                    raise ReadinessError("held_signal_incomplete")
                trend = momentum_sign(
                    bars, decision_ts=decision, lookback_days=SEAL_LOOKBACK_DAYS
                )
            except (
                ReadinessError,
                KeyError,
                IndexError,
                TypeError,
                ValueError,
                InvalidOperation,
            ):
                incomplete.add(symbol)

            stop = False
            try:
                stop = await stop_touched(
                    client,
                    symbol,
                    held=held,
                    entry=decimal(evidence["avg_price"]),
                    entered=dt.datetime.fromisoformat(claim["time"]),
                    now=now,
                    decision=decision,
                    bars=bars,
                )
            except (
                ReadinessError,
                KeyError,
                IndexError,
                TypeError,
                ValueError,
                InvalidOperation,
            ):
                incomplete.add(symbol)

            if symbol in incomplete:
                await journal.append(
                    f"assessment:{assessment_id}:{symbol}",
                    "assessment",
                    {
                        "symbol": symbol,
                        "time": now.isoformat(),
                        "reason": "exit_assessment_incomplete",
                    },
                )
            if trend != side and not stop:
                continue
        entry_key = claim["key"]
        await journal.append(
            f"exit_due:{entry_key}", "exit_due", {"entry_key": entry_key}
        )
        filters = lot_filters(symbol)
        step = decimal(
            filters.get("LOT_SIZE", filters.get("MARKET_LOT_SIZE"))["stepSize"]
        )
        qty = floor_to_step(abs(held), step)
        if qty != abs(held):
            raise ReadinessError("exit_lot_mismatch")
        await client.check(expected_fingerprint=fingerprint, require_available=False)
        attempt = attempts.get(entry_key, 0) + 1
        incomplete.add(symbol)  # A due exit remains exposed until a POST attempt.
        try:
            exchange_bound = await exchange_price_bound(client, symbol, side, filters)
            price, quoted_at, quote_started = await execution_quote(
                client, symbol, side
            )
            limit_price = ioc_limit(
                side,
                price,
                decimal(filters["PRICE_FILTER"]["tickSize"]),
                exchange_bound,
            )
        except ReadinessError:
            continue
        if await send(
            client,
            journal,
            fingerprint,
            symbol=symbol,
            side=side,
            qty=qty,
            signal=f"exit:{entry_key}:{attempt}",
            exit_order=True,
            entry_key=entry_key,
            reference=price,
            quote_started=quote_started,
            quote_time_ms=quoted_at,
            limit_price=limit_price,
            receipts=receipts,
        ):
            return

    income_ready = not isinstance(journal, Journal) or await _capture_pilot_costs(
        client, journal, dt.datetime.now(dt.UTC)
    )
    global_blocked = await _global_entry_blocked(journal)
    if (
        manage_only
        or not income_ready
        or global_blocked
        or bool(orders)
        or bool(incomplete)
        or state["killed"]
        or recovered_overrun
        or len(positions) >= getattr(settings, "position_limit", 2)
        or now >= EXPIRY
    ):
        return
    for symbol in sorted(UNIVERSE - positions.keys()):
        bars = await signal_bars(client, symbol, decision)
        trend = momentum_sign(
            bars, decision_ts=decision, lookback_days=SEAL_LOOKBACK_DAYS
        )
        filters = lot_filters(symbol)
        lot = filters["LOT_SIZE"]
        step = decimal(lot["stepSize"])
        sigma = realized_vol_annual(bars, decision_ts=decision)
        if trend is None or sigma is None:
            continue
        account = await client.check(expected_fingerprint=fingerprint)
        if await daily_income(client, dt.datetime.now(dt.UTC)) <= -DAILY_LOSS:
            raise ReadinessError("daily_loss_cap")
        exchange_bound = await exchange_price_bound(client, symbol, trend, filters)
        price, quoted_at, quote_started = await execution_quote(client, symbol, trend)
        limit_price = ioc_limit(
            trend, price, decimal(filters["PRICE_FILTER"]["tickSize"]), exchange_bound
        )
        qty = size_entry(entry_target(sigma), price, step)
        if not decimal(lot["minQty"]) <= qty <= decimal(lot["maxQty"]) or not decimal(
            filters["MIN_NOTIONAL"]["notional"]
        ) <= qty * limit_price <= min(account.available_usdt, ENTRY_CAP):
            continue
        if await send(
            client,
            journal,
            fingerprint,
            symbol=symbol,
            side=trend,
            qty=qty,
            signal=f"entry:{symbol}:{decision}",
            exit_order=False,
            quote_started=quote_started,
            quote_time_ms=quoted_at,
            reference=price,
            limit_price=limit_price,
            receipts=receipts,
        ):
            return  # One send at most per manual invocation.


async def recover_claim(
    client: ReadinessClient, journal: Journal, claim_key: str
) -> None:
    events = await journal.events()
    claim = events.get(f"claim:{claim_key}")
    if claim is None:
        raise ReadinessError("unknown_claim")
    if f"outcome:{claim_key}" not in events and not await settle(
        client, journal, claim
    ):
        raise ReadinessError("claim_still_unresolved")


async def execute(
    command: str, settings: PilotSettings, claim_key: str | None = None
) -> None:
    key = settings.key.get_secret_value()
    secret = settings.secret.get_secret_value()
    if not key.strip() or not secret.strip():
        raise ReadinessError("credentials_missing")
    if command != "readiness":
        if settings.database_url is None:
            raise ReadinessError("DATABASE_URL_missing")
        url = settings.database_url.get_secret_value()
        if not url.startswith("postgresql+asyncpg://"):
            raise ReadinessError("postgresql_database_url_required")
        if settings.receipt_dir is None:
            raise ReadinessError("BINANCE_USDM_LIVE_PILOT_RECEIPT_DIR_missing")
        receipts = Receipts(settings.receipt_dir, settings.fingerprint)
        try:
            async with open_journal(url, settings.fingerprint) as journal:
                if command == "kill":
                    if await journal.append("kill", "kill", {"killed": True}):
                        alert("kill", "P4 pilot killed", event_key="p4:kill")
                if command not in {"status", "kill"}:
                    await import_and_report_receipts(journal, receipts)
                if command not in {"status", "kill"}:
                    client = ReadinessClient(key, secret)
                    try:
                        await client.check(
                            expected_fingerprint=settings.fingerprint,
                            require_available=False,
                        )
                        if claim_key is not None:
                            await recover_claim(client, journal, claim_key)
                        else:
                            await run_pilot_once(
                                client,
                                journal,
                                settings,
                                manage_only=command == "manage-only",
                                receipts=receipts,
                            )
                    finally:
                        await client.aclose()
                print(
                    json.dumps(
                        {
                            **status(await journal.events()),
                            "pending_refusal_receipts": receipts.keys(),
                        },
                        sort_keys=True,
                    )
                )
        except DispatchLeaseLost as exc:
            # A later run or reconcile can import the receipt if this session is busy.
            try:
                async with open_journal(url, settings.fingerprint) as recovery:
                    await import_and_report_receipts(recovery, receipts)
            except (SQLAlchemyError, OSError, RuntimeError):
                raise ReadinessError(
                    f"refusal_receipt_pending:{exc.claim_key}"
                ) from None
            raise ReadinessError("journal_lease_lost") from None
        return
    client = ReadinessClient(key, secret)
    try:
        await client.check(expected_fingerprint=settings.fingerprint)
    finally:
        await client.aclose()
    print("READY")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        choices=("readiness", "run-once", "manage-only", "status", "kill", "reconcile"),
    )
    parser.add_argument("--confirm", action="store_true")
    parser.add_argument("--claim")
    args = parser.parse_args()
    if (args.command == "reconcile") != bool(args.claim):
        parser.error("--claim is required for reconcile")
    if os.environ.get("BINANCE_USDM_LIVE_PILOT_ENABLED") != "true" or not args.confirm:
        print("REFUSED: requires BINANCE_USDM_LIVE_PILOT_ENABLED=true and --confirm")
        return 2
    try:
        assert_limits_locked()
        asyncio.run(
            finish_alerts(
                execute(args.command, PilotSettings(_env_file=None), args.claim)
            )
        )
    except ValidationError:
        print("REFUSED: invalid pilot settings")
        return 2
    except ReadinessError as exc:
        print(f"REFUSED: {exc}")
        return 2
    except (
        SQLAlchemyError,
        OSError,
        RuntimeError,
        KeyError,
        TypeError,
        ValueError,
        InvalidOperation,
    ):
        print("REFUSED: pilot dependency or response failed")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
