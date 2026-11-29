"""One fixed DOGEUSDT order-path exercise on Binance USD-M Demo."""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import os
import time
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.binance_demo_order_ledger import BinanceDemoOrderLedger
from app.services.brokers.binance.demo.ledger.service import (
    ROUNDTRIP_TAG,
    BinanceDemoLedgerService,
)
from app.services.brokers.binance.futures_demo.execution_client import (
    BinanceFuturesDemoExecutionClient,
)

SYMBOL = "DOGEUSDT"
HOST = "demo-fapi.binance.com"
PRODUCT = "usdm_futures"
ENTRY_ID = "hk7405-doge-entry"
EXIT_IDS = tuple(f"hk7405-doge-exit-{tick}" for tick in range(1, 4))
CAP = Decimal("10")
PRICE_BOUND = Decimal("0.002")
TERMINAL = {"FILLED", "EXPIRED", "EXPIRED_IN_MATCH", "CANCELED"}


class EvidenceUnavailable(ValueError):
    """A fail-closed condition safe to show on the CLI."""


def now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def number(value: object, *, positive: bool = False) -> Decimal:
    parsed = Decimal(str(value))
    if not parsed.is_finite() or (positive and parsed <= 0):
        raise EvidenceUnavailable("Invalid numeric broker evidence")
    return parsed


def milliseconds(value: object) -> int:
    if type(value) is not int or value <= 0:
        raise EvidenceUnavailable("Invalid broker timestamp")
    return value


def ms_now() -> int:
    return time.time_ns() // 1_000_000


class Roundtrip:
    def __init__(
        self, client: BinanceFuturesDemoExecutionClient, session: AsyncSession
    ) -> None:
        self.client = client
        self.session = session
        self.ledger = BinanceDemoLedgerService(session)

    async def prove_position(self, expected: Decimal) -> None:
        position = await self.client.get_preparation_state(symbol=SYMBOL)
        if position.leverage != 1 or position.margin_type != "isolated":
            raise EvidenceUnavailable(
                "DOGEUSDT requires isolated margin and 1x leverage"
            )
        if position.position_amt != expected:
            raise EvidenceUnavailable("DOGEUSDT position disagrees with the ledger")
        if await self.client.has_roundtrip_open_orders(symbol=SYMBOL):
            raise EvidenceUnavailable("DOGEUSDT has an open order")

    async def limit(
        self, *, exit_order: bool, filters: dict
    ) -> tuple[Decimal, Decimal, int]:
        book = await self.client.get_roundtrip_market_data(symbol=SYMBOL)
        book_ms = milliseconds(book["time"])
        if not 0 <= ms_now() - book_ms <= 5_000:
            raise EvidenceUnavailable("DOGEUSDT REST book is stale")
        bid = number(book["bidPrice"], positive=True)
        ask = number(book["askPrice"], positive=True)
        if bid > ask:
            raise EvidenceUnavailable("DOGEUSDT REST book is crossed")
        tick = number(filters["PRICE_FILTER"]["tickSize"], positive=True)
        guard = bid * (1 - PRICE_BOUND) if exit_order else ask * (1 + PRICE_BOUND)
        rounding = ROUND_CEILING if exit_order else ROUND_FLOOR
        price = (guard / tick).to_integral_value(rounding=rounding) * tick
        price_filter = filters["PRICE_FILTER"]
        if (
            not number(price_filter["minPrice"])
            <= price
            <= number(price_filter["maxPrice"])
        ):
            raise EvidenceUnavailable("IOC limit outside Binance price filter")
        return price, ask, book_ms

    async def filters(self) -> dict:
        info = await self.client.get_symbol_info(symbol=SYMBOL)
        if info["status"] != "TRADING" or info["quoteAsset"] != "USDT":
            raise EvidenceUnavailable("DOGEUSDT trading filters unavailable")
        return {item["filterType"]: item for item in info["filters"]}

    @staticmethod
    def validate_qty(qty: Decimal, price: Decimal, filters: dict) -> None:
        lot = filters["LOT_SIZE"]
        if (
            not number(lot["minQty"], positive=True)
            <= qty
            <= number(lot["maxQty"], positive=True)
            or qty % number(lot["stepSize"], positive=True)
            or not 0 < qty * price <= CAP
        ):
            raise EvidenceUnavailable(
                "IOC quantity violates Binance lot filter or 10 USDT cap"
            )

    async def entry_plan(self, filters: dict) -> tuple[Decimal, Decimal, int]:
        await self.prove_position(Decimal(0))
        price, ask, book_ms = await self.limit(exit_order=False, filters=filters)
        minimum = number(filters["MIN_NOTIONAL"]["notional"], positive=True)
        lot = filters["LOT_SIZE"]
        step = number(lot["stepSize"], positive=True)
        target_qty = max(minimum * Decimal("1.01") / ask, number(lot["minQty"]))
        qty = (target_qty / step).to_integral_value(rounding=ROUND_CEILING) * step
        self.validate_qty(qty, price, filters)
        return qty, price, book_ms

    async def row(self, cid: str) -> BinanceDemoOrderLedger | None:
        row = await self.ledger.get_by_client_order_id(cid)
        if row is not None:
            metadata = row.extra_metadata or {}
            parent = None if cid == ENTRY_ID else ENTRY_ID
            if (
                metadata.get("source") != ROUNDTRIP_TAG
                or metadata.get("credential_fingerprint")
                != self.client.credential_fingerprint
                or row.product != PRODUCT
                or row.venue_host != HOST
                or row.parent_client_order_id != parent
                or row.side != ("BUY" if parent is None else "SELL")
                or row.order_type != "LIMIT"
                or row.qty <= 0
                or row.price is None
                or not 0 < row.qty * row.price <= CAP
            ):
                raise EvidenceUnavailable("Round-trip claim identity mismatch")
        return row

    async def dispatch(self, row: BinanceDemoOrderLedger, book_ms: int) -> None:
        # Only the process that inserted this unique, committed claim calls POST.
        # A failed POST or crash leaves the claim query-only forever.
        if not 0 <= ms_now() - book_ms <= 5_000:
            raise EvidenceUnavailable("IOC book expired after claim; POST was withheld")
        await self.client.submit_order(
            symbol=SYMBOL,
            side=row.side,
            order_type="LIMIT",
            qty=row.qty,
            price=row.price,
            time_in_force="IOC",
            client_order_id=row.client_order_id,
            reduce_only=row.parent_client_order_id is not None,
            position_side="BOTH",
            confirm=True,
        )

    async def settle(self, row: BinanceDemoOrderLedger) -> dict:
        known = (row.extra_metadata or {}).get("ioc")
        if known is not None:
            return known
        order = await self.client.get_order(
            symbol=SYMBOL, client_order_id=row.client_order_id
        )
        body = order.raw_response_redacted
        reducing = row.parent_client_order_id is not None
        filled = number(body["executedQty"])
        avg = number(body["avgPrice"])
        if (
            order.status not in TERMINAL
            or body.get("clientOrderId") != row.client_order_id
            or body.get("symbol") != SYMBOL
            or not order.broker_order_id.isdigit()
            or order.side != row.side
            or order.order_type != "LIMIT"
            or body.get("timeInForce") != "IOC"
            or body.get("reduceOnly") is not reducing
            or body.get("positionSide") != "BOTH"
            or number(body["origQty"]) != row.qty
            or number(body["price"]) != row.price
            or not 0 <= filled <= row.qty
            or (order.status == "FILLED") != (filled == row.qty)
            or (filled > 0 and avg <= 0)
            or (filled == 0 and avg != 0)
        ):
            raise EvidenceUnavailable(
                "Terminal IOC evidence unavailable; claim remains query-only"
            )
        facts = {
            "broker_order_id": order.broker_order_id,
            "status": order.status,
            "executed_qty": str(filled),
            "avg_price": str(avg),
            "cancelled_qty": str(row.qty - filled),
            "order_time": milliseconds(body["time"]),
            "update_time": milliseconds(body["updateTime"]),
        }
        cid = row.client_order_id
        at = now()
        if row.lifecycle_state != "planned":
            raise EvidenceUnavailable("Unexpected state for unsettled IOC claim")
        await self.ledger.record_previewed(client_order_id=cid, now=at)
        await self.ledger.record_validated(client_order_id=cid, now=at)
        await self.ledger.record_submitted(
            client_order_id=cid, broker_order_id=order.broker_order_id, now=at
        )
        if filled:
            await self.ledger.record_filled(
                client_order_id=cid,
                now=at,
                extra_metadata_merge={
                    "ioc": facts,
                    "filled_qty": str(filled),
                    "filled_avg_price": str(avg),
                },
            )
        else:
            await self.ledger.record_cancelled(
                client_order_id=cid,
                now=at,
                extra_metadata_merge={"ioc": facts},
            )
        await self.session.commit()
        return facts

    def claim_metadata(self) -> dict:
        return {
            "source": ROUNDTRIP_TAG,
            "credential_fingerprint": self.client.credential_fingerprint,
        }

    async def start(self, filters: dict) -> BinanceDemoOrderLedger:
        if await self.row(ENTRY_ID) is not None:
            raise EvidenceUnavailable("Entry already claimed; use status or recover")
        funding = await self.client.get_roundtrip_market_data(
            symbol=SYMBOL, funding=True
        )
        next_funding = milliseconds(funding["nextFundingTime"])
        if next_funding <= ms_now():
            raise EvidenceUnavailable("Next funding settlement unavailable")
        instrument_id = await self.ledger.resolve_or_create_instrument(
            venue="binance",
            product=PRODUCT,
            venue_symbol=SYMBOL,
            base_asset="DOGE",
            quote_asset="USDT",
        )
        await self.session.commit()
        qty, price, book_ms = await self.entry_plan(filters)
        reserved = await self.ledger.reserve_root_planned(
            instrument_id=instrument_id,
            product=PRODUCT,
            venue_host=HOST,
            client_order_id=ENTRY_ID,
            side="BUY",
            order_type="LIMIT",
            qty=qty,
            price=price,
            notional_usdt=qty * price,
            extra_metadata={**self.claim_metadata(), "next_funding_ms": next_funding},
            idempotency_metadata={"source": ROUNDTRIP_TAG},
            global_open_root_cap=1,
            now=now(),
        )
        if reserved.status != "reserved":
            raise EvidenceUnavailable("DOGEUSDT root reservation refused")
        root = await self.row(ENTRY_ID)
        assert root is not None
        await self.prove_position(Decimal(0))
        await self.dispatch(root, book_ms)
        return root

    async def exit_leg(
        self, root: BinanceDemoOrderLedger, cid: str, remaining: Decimal
    ) -> BinanceDemoOrderLedger:
        await self.prove_position(remaining)
        filters = await self.filters()
        price, _, book_ms = await self.limit(exit_order=True, filters=filters)
        self.validate_qty(remaining, price, filters)
        row = await self.ledger.record_planned(
            instrument_id=root.instrument_id,
            product=PRODUCT,
            venue_host=HOST,
            client_order_id=cid,
            parent_client_order_id=ENTRY_ID,
            side="SELL",
            order_type="LIMIT",
            qty=remaining,
            price=price,
            notional_usdt=remaining * price,
            extra_metadata=self.claim_metadata(),
            now=now(),
        )
        await self.session.commit()
        await self.prove_position(remaining)
        await self.dispatch(row, book_ms)
        return row

    async def finish(self, root: BinanceDemoOrderLedger) -> dict:
        metadata = root.extra_metadata or {}
        if root.lifecycle_state == "reconciled":
            return metadata["roundtrip_evidence"]
        entry = await self.settle(root)
        legs = [(root, entry)]
        remaining = number(entry["executed_qty"])
        for cid in EXIT_IDS:
            row = await self.row(cid)
            if row is None:
                if remaining == 0:
                    break
                row = await self.exit_leg(root, cid, remaining)
            if row.qty != remaining or row.instrument_id != root.instrument_id:
                raise EvidenceUnavailable(
                    "Exit claim disagrees with the proven remaining quantity"
                )
            leg = await self.settle(row)
            legs.append((row, leg))
            remaining -= number(leg["executed_qty"])
        await self.prove_position(remaining)
        if remaining:
            raise EvidenceUnavailable(
                "Exit IOC budget exhausted with DOGEUSDT exposure"
            )
        return await self.reconcile(root, legs)

    async def reconcile(
        self,
        root: BinanceDemoOrderLedger,
        legs: list[tuple[BinanceDemoOrderLedger, dict]],
    ) -> dict:
        entry = legs[0][1]
        start = entry["order_time"]
        end = max(leg["update_time"] for _, leg in legs)
        if not start <= end:
            raise EvidenceUnavailable("Invalid broker order window")
        income = {
            kind: await self.client.get_roundtrip_income(
                symbol=SYMBOL,
                start_ms=start,
                end_ms=end,
                income_type=kind,
            )
            for kind in ("REALIZED_PNL", "COMMISSION", "FUNDING_FEE")
        }
        for kind, rows in income.items():
            if any(
                row["incomeType"] != kind
                or not start <= milliseconds(row["time"]) <= end
                for row in rows
            ):
                raise EvidenceUnavailable("Income evidence outside the order window")
        evidence = {}
        all_trade_ids: set[str] = set()
        for row, leg in legs:
            trades = await self.client.get_roundtrip_trades(
                symbol=SYMBOL, order_id=leg["broker_order_id"]
            )
            if sum(number(t["qty"], positive=True) for t in trades) != number(
                leg["executed_qty"]
            ):
                raise EvidenceUnavailable(
                    "Account trades do not cover the IOC executed quantity"
                )
            trade_ids = {str(t["id"]) for t in trades}
            if (
                len(trade_ids) != len(trades)
                or trade_ids & all_trade_ids
                or any(
                    str(t["orderId"]) != leg["broker_order_id"]
                    or t["side"] != row.side
                    or t["positionSide"] != "BOTH"
                    or not start <= milliseconds(t["time"]) <= end
                    for t in trades
                )
            ):
                raise EvidenceUnavailable("Account trade identity mismatch")
            all_trade_ids.update(trade_ids)
            commissions = [
                r for r in income["COMMISSION"] if str(r["tradeId"]) in trade_ids
            ]
            pnl = [r for r in income["REALIZED_PNL"] if str(r["tradeId"]) in trade_ids]
            for trade in trades:
                tid = str(trade["id"])
                asset = trade["commissionAsset"]
                commission = sum(
                    number(r["income"])
                    for r in commissions
                    if str(r["tradeId"]) == tid and r["asset"] == asset
                )
                realized = sum(
                    number(r["income"])
                    for r in pnl
                    if str(r["tradeId"]) == tid and r["asset"] == "USDT"
                )
                if commission != -number(trade["commission"]) or realized != number(
                    trade["realizedPnl"]
                ):
                    raise EvidenceUnavailable(
                        "Income rows do not yet reconcile with account trades"
                    )
            evidence[row.client_order_id] = {
                **leg,
                "trades": trades,
                "commission_income": commissions,
                "realized_pnl_income": pnl,
            }
        funding = income["FUNDING_FEE"]
        if any(
            str(r["tradeId"]) not in all_trade_ids
            for kind in ("REALIZED_PNL", "COMMISSION")
            for r in income[kind]
        ):
            raise EvidenceUnavailable("Unexpected DOGEUSDT income in the order window")
        crossed = (root.extra_metadata or {})["next_funding_ms"] <= end and bool(
            number(entry["executed_qty"])
        )
        result = {
            "symbol": SYMBOL,
            "window_ms": [start, end],
            "outcome": "reconciled"
            if number(entry["executed_qty"])
            else "entry_unfilled",
            "orders": evidence,
            "funding_rows": funding,
            "funding_status": (
                "funding_income_observed"
                if crossed and funding
                else "funding_evidence_pending"
                if crossed
                else "funding_not_exercised"
            ),
        }
        if crossed and not funding:
            raise EvidenceUnavailable(
                "Funding settlement crossed; income evidence pending"
            )
        at = now()
        for row, _ in reversed(legs):
            if row.lifecycle_state == "filled":
                await self.ledger.record_closed(
                    client_order_id=row.client_order_id, now=at
                )
            await self.ledger.record_reconciled(
                client_order_id=row.client_order_id,
                now=at,
                extra_metadata_merge={
                    "roundtrip_evidence": result
                    if row.client_order_id == ENTRY_ID
                    else evidence[row.client_order_id],
                },
            )
        await self.session.commit()
        return result


async def run(mode: str, confirm: bool) -> dict:
    if os.environ.get("BINANCE_FUTURES_DEMO_ENABLED") != "true":
        raise EvidenceUnavailable("Set BINANCE_FUTURES_DEMO_ENABLED=true to opt in")
    if mode in {"run", "recover"} and not confirm:
        raise EvidenceUnavailable("Order-capable modes require --confirm")
    if (
        os.environ.get("BINANCE_FUTURES_DEMO_BASE_URL", f"https://{HOST}")
        != f"https://{HOST}"
    ):
        raise EvidenceUnavailable(
            "Only the exact Binance USD-M Demo origin is permitted"
        )
    client = BinanceFuturesDemoExecutionClient.from_env()
    try:
        from app.core.db import AsyncSessionLocal

        async with AsyncSessionLocal() as session:
            exercise = Roundtrip(client, session)
            if mode == "preview":
                qty, price, _ = await exercise.entry_plan(await exercise.filters())
                return {"symbol": SYMBOL, "qty": str(qty), "entry_limit": str(price)}
            if mode == "status":
                rows = {}
                for cid in (ENTRY_ID, *EXIT_IDS):
                    row = await exercise.row(cid)
                    if row is not None:
                        metadata = row.extra_metadata or {}
                        rows[cid] = {
                            "state": row.lifecycle_state,
                            "ioc": metadata.get("ioc"),
                            "roundtrip_evidence": metadata.get("roundtrip_evidence"),
                        }
                return {"symbol": SYMBOL, "orders": rows}
            root = (
                await exercise.start(await exercise.filters())
                if mode == "run"
                else await exercise.row(ENTRY_ID)
            )
            if root is None:
                raise EvidenceUnavailable("No committed entry claim to recover")
            return await exercise.finish(root)
    finally:
        await client.aclose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("preview", "run", "status", "recover"))
    parser.add_argument(
        "--confirm",
        action="store_true",
        help="Authorize this invocation to send demo orders",
    )
    args = parser.parse_args(argv)
    try:
        result = asyncio.run(run(args.mode, args.confirm))
    except EvidenceUnavailable as exc:
        print(json.dumps({"error": str(exc)}))
        return 2
    except Exception as exc:
        # HTTP exceptions can contain signed URLs. Report the class only.
        print(
            json.dumps(
                {
                    "error": type(exc).__name__,
                    "next_action": "check status and recover by claim",
                }
            )
        )
        return 2
    print(json.dumps(result))
    return 2 if result.get("outcome") == "entry_unfilled" else 0


if __name__ == "__main__":
    raise SystemExit(main())
