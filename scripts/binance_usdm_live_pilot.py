"""Manual, default-off Binance USD-M TREND-TSMOM pilot."""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import hashlib
import json
import os
import time
import uuid
from decimal import Decimal, InvalidOperation
from typing import Any

from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError

from app.services.brokers.binance.trend.constants import (
    SEAL_HARD_STOP_FRACTION,
    SEAL_LOOKBACK_DAYS,
)
from app.services.brokers.binance.trend.sizing import floor_to_step, target_notional
from app.services.brokers.binance.trend.strategy import (
    FOUR_HOUR_MS,
    TrendBar4h,
    momentum_sign,
    realized_vol_annual,
    required_close_times,
)
from app.services.brokers.binance.usdm_live_pilot.config import PilotSettings
from app.services.brokers.binance.usdm_live_pilot.journal import Journal, open_journal
from app.services.brokers.binance.usdm_live_pilot.readiness import (
    LEVERAGE,
    UNIVERSE,
    OrderNotSent,
    OrderRejected,
    ReadinessClient,
    ReadinessError,
)

ENTRY_CAP = Decimal("60")
BUFFER = Decimal("1.02")
FILL_HALT = Decimal("63")
DAILY_LOSS = Decimal("50")
MAX_POSITIONS = 4
EXPIRY = dt.datetime(2027, 1, 1, tzinfo=dt.UTC)
ORDER = "/fapi/v1/order"


def assert_limits_locked() -> None:
    if (
        (ENTRY_CAP, BUFFER, FILL_HALT, DAILY_LOSS, MAX_POSITIONS, LEVERAGE)
        != (60, Decimal("1.02"), 63, 50, 4, 1)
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


def size_entry(target: Decimal, price: Decimal, step: Decimal) -> Decimal:
    return floor_to_step(min(target, ENTRY_CAP / BUFFER) / price, step)


async def read(
    client: ReadinessClient, path: str, *, signed: bool = True, **fields: str
) -> Any:
    return await client.request(f"/fapi/{path}", fields=fields, signed=signed)


async def daily_income(client: ReadinessClient, now: dt.datetime) -> Decimal:
    start = int(
        now.replace(hour=0, minute=0, second=0, microsecond=0).timestamp() * 1000
    )
    end = int(now.timestamp() * 1000)
    total = Decimal(0)
    for kind in ("REALIZED_PNL", "COMMISSION", "FUNDING_FEE"):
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
    end = int(now.timestamp() // 60) * 60_000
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
    # Start at the current end so earlier gaps cannot hide recent evidence.
    for stop in range(end, start, -500 * 60_000):
        cursor = max(start, stop - 500 * 60_000)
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
                    return True
            complete &= times == list(range(cursor, stop, 60_000))
        except (
            ReadinessError,
            KeyError,
            IndexError,
            TypeError,
            ValueError,
            InvalidOperation,
        ):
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
        or decimal(result["origQty"]) != decimal(claim["qty"])
        or not 0 <= qty <= decimal(claim["qty"])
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
    await journal.append(f"outcome:{claim['key']}", "outcome", outcome)
    return True


class DispatchLeaseLost(RuntimeError):
    def __init__(
        self, claim_key: str, refusal_reason: str = "journal_lease_lost_before_post"
    ) -> None:
        super().__init__("journal_lease_lost")
        self.claim_key = claim_key
        self.refusal_reason = refusal_reason


async def record_refusal(journal: Journal, key: str, reason: str) -> None:
    await journal.append(
        f"outcome:{key}",
        "outcome",
        {"qty": "0", "notional": "0", "overrun": False, "reason": reason},
    )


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
    if not await journal.append(f"claim:{key}", "claim", claim):
        return False
    fields = {
        "symbol": symbol,
        "side": side,
        "type": "MARKET",
        "positionSide": "BOTH",
        "quantity": format(qty, "f"),
        "newClientOrderId": key,
        "reduceOnly": "true" if exit_order else "false",
    }
    try:
        await journal.check()
    except (SQLAlchemyError, OSError, RuntimeError) as exc:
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
        try:
            await journal.check()
            await record_refusal(journal, key, str(exc))
        except (SQLAlchemyError, OSError, RuntimeError) as journal_error:
            raise DispatchLeaseLost(key, str(exc)) from journal_error
        return isinstance(exc, OrderRejected)
    except ReadinessError:
        pass
    await settle(client, journal, claim)
    return True


def status(events: dict[str, dict]) -> dict:
    return {
        "killed": "kill" in events,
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


async def run_tick(
    client: ReadinessClient,
    journal: Journal,
    settings: PilotSettings,
    *,
    manage_only: bool,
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
        step = decimal(lot_filters(symbol)["MARKET_LOT_SIZE"]["stepSize"])
        qty = floor_to_step(abs(held), step)
        if qty != abs(held):
            raise ReadinessError("exit_lot_mismatch")
        await client.check(expected_fingerprint=fingerprint, require_available=False)
        entry_key = claim["key"]
        await journal.append(
            f"exit_due:{entry_key}", "exit_due", {"entry_key": entry_key}
        )
        attempt = attempts.get(entry_key, 0) + 1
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
        ):
            return

    if (
        manage_only
        or bool(orders)
        or bool(incomplete)
        or state["killed"]
        or recovered_overrun
        or len(positions) >= MAX_POSITIONS
        or now >= EXPIRY
    ):
        return
    for symbol in sorted(UNIVERSE - positions.keys()):
        bars = await signal_bars(client, symbol, decision)
        trend = momentum_sign(
            bars, decision_ts=decision, lookback_days=SEAL_LOOKBACK_DAYS
        )
        filters = lot_filters(symbol)
        lot = filters["MARKET_LOT_SIZE"]
        step = decimal(lot["stepSize"])
        sigma = realized_vol_annual(bars, decision_ts=decision)
        if trend is None or sigma is None:
            continue
        account = await client.check(expected_fingerprint=fingerprint)
        if await daily_income(client, dt.datetime.now(dt.UTC)) <= -DAILY_LOSS:
            raise ReadinessError("daily_loss_cap")
        quote_started = time.monotonic()
        quote = await read(client, "v1/ticker/bookTicker", signed=False, symbol=symbol)
        if (
            quote.get("symbol") != symbol
            or type(quote.get("time")) is not int
            or not 0 <= time.time_ns() // 1_000_000 - quote["time"] <= 2000
        ):
            raise ReadinessError("entry_quote_invalid")
        price = decimal(quote["askPrice"] if trend == "BUY" else quote["bidPrice"])
        if price <= 0:
            raise ReadinessError("entry_quote_invalid")
        qty = size_entry(target_notional(sigma), price, step)
        if (
            not decimal(lot["minQty"]) <= qty <= decimal(lot["maxQty"])
            or not decimal(filters["MIN_NOTIONAL"]["notional"])
            <= qty * price
            <= account.available_usdt
        ):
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
            quote_time_ms=quote["time"],
            reference=price,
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
        try:
            async with open_journal(url, settings.fingerprint) as journal:
                if command == "kill":
                    await journal.append("kill", "kill", {"killed": True})
                elif command != "status":
                    client = ReadinessClient(key, secret)
                    try:
                        await client.check(
                            expected_fingerprint=settings.fingerprint,
                            require_available=False,
                        )
                        if claim_key is not None:
                            await recover_claim(client, journal, claim_key)
                        else:
                            await run_tick(
                                client,
                                journal,
                                settings,
                                manage_only=command == "manage-only",
                            )
                    finally:
                        await client.aclose()
                print(json.dumps(status(await journal.events()), sort_keys=True))
        except DispatchLeaseLost as exc:
            # The old session has closed. Only a newly acquired lease may
            # settle this locally proven pre-wire failure.
            async with open_journal(url, settings.fingerprint) as recovery:
                await recovery.check()
                await record_refusal(recovery, exc.claim_key, exc.refusal_reason)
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
        asyncio.run(execute(args.command, PilotSettings(_env_file=None), args.claim))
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
