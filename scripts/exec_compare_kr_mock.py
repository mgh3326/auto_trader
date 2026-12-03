"""Manual paired KR mock execution and offline NXT replay (hk 8234)."""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
from contextlib import closing
from datetime import UTC, datetime, time
from decimal import Decimal
from pathlib import Path
from typing import Any

from app.services.kr_session_replay.exec_compare import (
    ARMS,
    MAX_QUOTE_AGE,
    STRATEGY,
    Entry,
    arm_prices,
    outcome,
    replay,
)
from app.services.kr_session_replay.segments import at_kst, kst

NXT_WINDOWS = {"nxt_pre": (time(8), time(8, 50)), "nxt_after": (time(15, 40), time(20))}
MAX_PLANS = 20


def now() -> datetime:
    return datetime.now(UTC)


def emit(value: Any) -> None:
    print(json.dumps(value, default=str, ensure_ascii=False))


def row_for(
    entry: Entry, venue: str, arm: str, price: Decimal | None, ask: Decimal | None
) -> dict:
    return {
        "strategy": STRATEGY,
        "plan_id": entry.plan_id,
        "symbol": entry.symbol,
        "venue": venue,
        "arm": arm,
        "limit": price,
        "decision_price": ask,
        "decided_at": entry.decided_at.isoformat(),
        "expires_at": entry.expires_at.isoformat(),
    }


def replay_file(args: argparse.Namespace) -> None:
    from app.services.kr_session_replay.book_tape import read_book_tape

    plan = json.loads(args.plan.read_text())
    entry = Entry(
        plan["plan_id"],
        plan["symbol"],
        Decimal(plan["price"]),
        Decimal(plan["upper"]),
        datetime.fromisoformat(plan["decided_at"]),
        datetime.fromisoformat(plan["expires_at"]),
    )
    if any(t.utcoffset() is None for t in (entry.decided_at, entry.expires_at)):
        raise ValueError("시간대가 포함된 시각이 필요합니다")
    day = kst(entry.decided_at).date()
    opens, closes = (at_kst(day, t) for t in NXT_WINDOWS[args.session])
    tape = read_book_tape(args.tape_root, day, [entry.symbol])[entry.symbol]
    ask, checks = replay(
        entry, tape, opens_at=opens, closes_at=closes, observed_at=now()
    )
    for arm, (price, check) in zip(ARMS, checks, strict=True):
        emit(
            {
                **row_for(entry, args.session, arm, price, ask),
                "status": check.status,
                "reason": check.reason,
                "fill_at": check.fill.at.isoformat() if check.fill else None,
                "fill_price": check.fill.price if check.fill else None,
                "unobserved_before_fill": check.unobserved_before_fill,
                "closes_at": closes.isoformat(),
            }
        )


async def active_plans(db, moment: datetime, limit: int) -> list:
    from sqlalchemy import select, text

    from app.models.level_plan import batches, plans
    from app.services.level_plans.vocabulary import live_batch_predicate

    # Rank before filtering active state, so a new watch row supersedes a buy.
    latest_batch = (
        select(batches.c.id)
        .where(
            batches.c.market == "kr",
            batches.c.observed_at <= moment,
            text(live_batch_predicate()),
        )
        .order_by(batches.c.observed_at.desc(), batches.c.id.desc())
        .limit(1)
        .scalar_subquery()
    )
    stmt = (
        select(plans)
        .where(
            plans.c.batch_id == latest_batch,
            plans.c.state == "active",
            (plans.c.side == "buy") | plans.c.side.is_(None),
            plans.c.valid_until > moment,
        )
        .order_by(plans.c.id)
        .limit(limit)
    )
    return list((await db.execute(stmt)).mappings())


async def fresh_ask(symbol: str) -> tuple[Decimal, datetime] | None:
    from app.services.brokers.kis import KISClient
    from app.services.order_proposals.mandate_quote import (
        parse_kis_book,
        resolve_book_at,
    )

    snapshot, extra = await KISClient().inquire_orderbook_snapshot(symbol, market="J")
    moment = now()
    book = parse_kis_book(snapshot, output2=extra)
    at = resolve_book_at(book.broker_book_time, book.broker_book_date, moment)
    if at is None or not timedelta_valid(moment, at) or book.best_ask is None:
        return None
    return book.best_ask, at


def timedelta_valid(moment: datetime, stamped: datetime) -> bool:
    age = moment - stamped
    return 0 <= age.total_seconds() and age <= MAX_QUOTE_AGE


def journal_at(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path)
    db.execute(
        "CREATE TABLE IF NOT EXISTS pairs (key TEXT PRIMARY KEY, payload TEXT NOT NULL)"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS cancel_attempts ("
        "correlation TEXT PRIMARY KEY, child_order_id TEXT)"
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS evidence ("
        "correlation TEXT PRIMARY KEY, status TEXT NOT NULL, fill_price TEXT)"
    )
    return db


async def send_pair(journal, plan, ask, stamped, closes, place) -> None:
    moment = now()
    entry = Entry(
        plan.id,
        plan.symbol,
        plan.price_lower or plan.buy_limit_price,
        plan.price_upper or plan.buy_max_price,
        moment,
        min(plan.valid_until, closes),
    )
    if moment >= entry.expires_at or not timedelta_valid(moment, stamped):
        return
    prices = arm_prices(entry, ask)
    if any(price != price.to_integral_value() for price in prices):
        return
    key = f"{kst(moment).date()}:{plan.symbol}:{plan.plan_version}"
    rows = [
        {
            **row_for(entry, "krx_regular", arm, price, ask),
            "closes_at": closes.isoformat(),
            "correlation": f"{STRATEGY}:{key}:{arm}",
        }
        for arm, price in zip(ARMS, prices, strict=True)
    ]
    # The pair claim freezes both prices. A later ask can't generate another
    # reservation for the same arm, including after an ambiguous send.
    with journal:
        claim = journal.execute(
            "INSERT OR IGNORE INTO pairs VALUES (?, ?)",
            (key, json.dumps(rows, default=str)),
        ).rowcount
    if claim != 1:
        return

    async def still_valid() -> None:
        moment = now()
        if moment >= entry.expires_at or not timedelta_valid(moment, stamped):
            raise ValueError("decision_expired")

    still_valid.run_at_transport_edge = True

    for row, price in zip(rows, prices, strict=True):
        try:
            await still_valid()
        except ValueError:
            result = {
                "success": False,
                "status": "not_submitted",
                "dispatch_started": False,
                "reconcile_required": False,
                "reason": "decision_expired",
            }
        else:
            result = await place(
                symbol=entry.symbol,
                side="buy",
                quantity=1,
                price=int(price),
                exchange="KRX",
                dry_run=False,
                strategy=f"{STRATEGY}.{row['arm']}",
                rung=row["correlation"],
                correlation_id=row["correlation"],
                pre_send_hook=still_valid,
            )
        no_dispatch = (
            result.get("status") == "not_submitted"
            and result.get("dispatch_started") is False
            and result.get("reconcile_required") is False
            and "existing_ledger_status" not in result
        )
        if no_dispatch:
            with journal:
                journal.execute(
                    "INSERT OR IGNORE INTO evidence VALUES (?, 'not_dispatched', NULL)",
                    (row["correlation"],),
                )
        emit(
            {
                **row,
                "dispatch_success": result.get("success") is True,
                "not_dispatched": no_dispatch,
            }
        )


async def finish_order(
    journal, row, order, cancel, reconcile, record_cancel_ack, *, expiry=None
) -> bool:
    from app.services.kiwoom_mock_place import broker_order_id_from

    correlation = row["correlation"]
    receipt = journal.execute(
        "SELECT child_order_id FROM cancel_attempts WHERE correlation = ?",
        (correlation,),
    ).fetchone()
    if receipt and receipt[0]:
        await record_cancel_ack(
            original_client_order_id=order.client_order_id, child_order_id=receipt[0]
        )

    async def inspect() -> dict:
        result = await reconcile(
            dry_run=True,
            limit=1,
            preview_client_order_id=order.client_order_id,
        )
        if result.get("success") is not True:
            return {}
        return next(
            (
                item
                for item in result["reconciled"]
                if item["client_order_id"] == order.client_order_id
                and item["broker_order_id"] == order.broker_order_id
            ),
            {},
        )

    def record(evidence: dict) -> bool:
        verdict = evidence.get("verdict")
        qty = evidence.get("filled_qty")
        price = evidence.get("avg_price")
        if verdict == "filled" and qty == 1 and price is not None:
            status = (
                "fillable"
                if expiry is not None and now() < expiry
                else "undeterminable"
            )
        elif verdict in {"cancelled", "expired"} and qty in (None, 0):
            status = "not_fillable"
        else:
            return False
        with journal:
            journal.execute(
                "INSERT OR IGNORE INTO evidence VALUES (?, ?, ?)",
                (correlation, status, str(price) if price is not None else None),
            )
        return True

    evidence = await inspect()
    if record(evidence):
        return True
    if (
        cancel is None
        or evidence.get("verdict") != "pending"
        or order.trading_day != kst(now()).strftime("%Y%m%d")
    ):
        return False
    with journal:
        claim = journal.execute(
            "INSERT OR IGNORE INTO cancel_attempts (correlation) VALUES (?)",
            (correlation,),
        ).rowcount
    if claim:
        response = await cancel(
            order_id=order.broker_order_id, symbol=row["symbol"], cancel_quantity=1
        )
        child_id = broker_order_id_from(response.get("broker_response") or {})
        acknowledged = response.get("success") is True and child_id not in (
            None,
            order.broker_order_id,
        )
        if acknowledged:
            with journal:
                journal.execute(
                    "UPDATE cancel_attempts SET child_order_id = ? WHERE correlation = ?",
                    (child_id, correlation),
                )
            await record_cancel_ack(
                original_client_order_id=order.client_order_id, child_order_id=child_id
            )
        emit({**row, "cancel_acknowledged": acknowledged})
        return record(await inspect())
    return False


async def observed_rows(
    db, journal, *, cancel=None, reconcile=None, record_cancel_ack=None
) -> list[dict]:
    from sqlalchemy import select

    from app.models.execution_ledger import ExecutionLedger, execution_ledger_in_effect
    from app.services.kiwoom_execution_ledger import KIWOOM_ACCOUNT_MODE, KIWOOM_VENUE
    from app.services.kiwoom_mock_order_ledger_service import (
        KiwoomMockOrderLedgerService,
        build_client_order_id,
        kr_trading_day,
    )
    from app.services.kr_session_replay.reader import minute_bars, official_closes
    from app.services.market_events.session_calendar import next_trading_session

    result = []
    moment = now()
    for (payload,) in journal.execute("SELECT payload FROM pairs ORDER BY key"):
        for row in json.loads(payload):
            status = "undeterminable"
            fill_at = fill_price = None
            decision = datetime.fromisoformat(row["decided_at"])
            expiry = datetime.fromisoformat(row["expires_at"])
            closes = datetime.fromisoformat(row["closes_at"])
            day = kst(decision).date()
            trading_day = kr_trading_day(decision)
            order_key = build_client_order_id(
                symbol=row["symbol"],
                side="buy",
                quantity=1,
                price=int(Decimal(row["limit"])),
                exchange="KRX",
                trading_day=trading_day,
                rung=row["correlation"],
            )
            order = await KiwoomMockOrderLedgerService(db).get_order(order_key)
            broker_id = None
            if (
                order is not None
                and order.account_mode == "kiwoom_mock"
                and order.operation_kind == "place"
                and order.trading_day == trading_day
                and order.symbol == row["symbol"]
            ):
                broker_id = order.broker_order_id
            if reconcile is not None:
                if order is not None and order.status in {
                    "filled",
                    "cancelled",
                    "expired",
                    "rejected",
                }:
                    continue
                settled = journal.execute(
                    "SELECT 1 FROM evidence WHERE correlation = ?",
                    (row["correlation"],),
                ).fetchone()
                if settled:
                    continue
                if moment < expiry:
                    if (
                        broker_id
                        and order.status == "accepted"
                        and await finish_order(
                            journal,
                            row,
                            order,
                            None,
                            reconcile,
                            record_cancel_ack,
                            expiry=expiry,
                        )
                    ):
                        continue
                    result.append({"deadline": expiry})
                    continue
                if broker_id and await finish_order(
                    journal,
                    row,
                    order,
                    cancel if day == kst(moment).date() else None,
                    reconcile,
                    record_cancel_ack,
                ):
                    continue
                result.append({"unresolved": row["correlation"]})
                continue
            if broker_id:
                fill = await db.scalar(
                    select(ExecutionLedger)
                    .where(
                        ExecutionLedger.broker == "kiwoom",
                        ExecutionLedger.account_mode == KIWOOM_ACCOUNT_MODE,
                        ExecutionLedger.venue == KIWOOM_VENUE,
                        ExecutionLedger.broker_order_id == broker_id,
                        ExecutionLedger.correlation_id == row["correlation"],
                        ExecutionLedger.symbol == row["symbol"],
                        ExecutionLedger.side == "buy",
                        ExecutionLedger.filled_at >= decision,
                        ExecutionLedger.filled_at < at_kst(day, time.max),
                        execution_ledger_in_effect(),
                    )
                    .order_by(
                        (ExecutionLedger.filled_at_basis == "broker_fill_time")
                        .desc()
                        .nulls_last(),
                        ExecutionLedger.filled_at,
                    )
                    .limit(1)
                )
                if fill is not None and fill.filled_qty == 1:
                    fill_price = fill.filled_price
                    if fill.filled_at_basis == "broker_fill_time":
                        fill_at = fill.filled_at
                        status = (
                            "fillable"
                            if decision <= fill_at < expiry
                            else "not_fillable"
                        )
                elif order.status == "filled" and order.filled_qty == 1:
                    fill_price = order.avg_fill_price
                elif order.status in {"cancelled", "expired"} and not order.filled_qty:
                    status = "not_fillable"
            if status == "undeterminable":
                saved = journal.execute(
                    "SELECT status, fill_price FROM evidence WHERE correlation = ?",
                    (row["correlation"],),
                ).fetchone()
                if saved is not None:
                    status, price = saved
                    if fill_price is None and price is not None:
                        fill_price = Decimal(price)
            bars = (await minute_bars(db, [row["symbol"]], day))[row["symbol"]]
            official = (await official_closes(db, [row["symbol"]], day)).get(
                row["symbol"]
            )
            d1 = next_trading_session("kr", day)
            references = await official_closes(db, [row["symbol"]], d1) if d1 else {}
            d1_close = references.get(row["symbol"])
            result.append(
                {
                    **row,
                    "status": status,
                    "fill_at": fill_at,
                    "fill_price": fill_price,
                    "eventual_execution": fill_price is not None,
                    "fill_timing_unknown": status == "undeterminable"
                    and fill_price is not None,
                    **outcome(
                        status=status,
                        decision_price=Decimal(row["decision_price"]),
                        fill_at=fill_at,
                        fill_price=fill_price,
                        bars=bars,
                        venue="KRX",
                        closes_at=closes,
                        next_close=d1_close.close if d1_close else None,
                        official_close=official,
                    ),
                }
            )
    return result


async def once(args: argparse.Namespace) -> int:
    if not args.confirm:
        emit(
            {
                "dry_run": True,
                "max_plans": args.limit,
                "arms": ARMS,
                "venue": "krx_regular",
            }
        )
        return 0

    from app.services.kiwoom_mock_place import (
        mock_config_error,
        new_kiwoom_mock_client,
        place_kiwoom_mock_order,
    )

    if mock_config_error() is not None:
        emit({"error": "kiwoom_mock_gate_refused"})
        return 2

    from app.services.brokers.kiwoom.client import (
        KiwoomConfigurationError,
        KiwoomEndpointError,
    )

    try:
        new_kiwoom_mock_client()
    except (KiwoomConfigurationError, KiwoomEndpointError):
        emit({"error": "kiwoom_mock_gate_refused"})
        return 2

    from app.core.db import AsyncSessionLocal
    from app.mcp_server.tooling.orders_kiwoom_variants import (
        _kiwoom_mock_cancel_confirmed_impl,
    )
    from app.services.kiwoom_mock_order_ledger_service import (
        KiwoomMockOrderLedgerService,
    )
    from app.services.kiwoom_mock_reconcile import kiwoom_mock_reconcile_orders_impl
    from app.services.market_events.session_calendar import regular_session_bounds

    async def record_cancel_ack(**kwargs) -> None:
        async with AsyncSessionLocal() as db:
            await KiwoomMockOrderLedgerService(db).record_kr_cancel_ack(**kwargs)

    moment = now()
    bounds = regular_session_bounds("kr", kst(moment).date())
    with closing(journal_at(args.journal)) as journal:
        async with AsyncSessionLocal() as db:
            await observed_rows(
                db,
                journal,
                cancel=_kiwoom_mock_cancel_confirmed_impl,
                reconcile=kiwoom_mock_reconcile_orders_impl,
                record_cancel_ack=record_cancel_ack,
            )
            if bounds and bounds[0] <= moment < bounds[1]:
                for plan in await active_plans(db, moment, args.limit):
                    if now() >= bounds[1]:
                        break
                    try:
                        quote = await fresh_ask(plan.symbol)
                    except Exception as exc:  # noqa: BLE001 — a failed read skips this pair
                        emit({"plan_id": plan.id, "quote_error": type(exc).__name__})
                        continue
                    if quote is not None:
                        await send_pair(
                            journal, plan, *quote, bounds[1], place_kiwoom_mock_order
                        )
        retries = 0
        while True:
            async with AsyncSessionLocal() as db:
                waiting = await observed_rows(
                    db,
                    journal,
                    cancel=_kiwoom_mock_cancel_confirmed_impl,
                    reconcile=kiwoom_mock_reconcile_orders_impl,
                    record_cancel_ack=record_cancel_ack,
                )
            if not waiting:
                break
            unresolved = [row["unresolved"] for row in waiting if "unresolved" in row]
            deadlines = [row["deadline"] for row in waiting if "deadline" in row]
            if unresolved and retries < 3:
                retries += 1
                await asyncio.sleep(2)
            elif deadlines:
                await asyncio.sleep(max(0, (min(deadlines) - now()).total_seconds()))
                retries = 0
            else:
                emit({"error": "expired_orders_unresolved", "orders": unresolved})
                return 3
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--once", action="store_true")
    mode.add_argument("--replay", action="store_true")
    permission = parser.add_mutually_exclusive_group()
    permission.add_argument("--confirm", action="store_true")
    permission.add_argument("--dry-run", action="store_true")
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--journal", type=Path, default=Path("exec-compare-kr.sqlite3"))
    parser.add_argument("--plan", type=Path)
    parser.add_argument("--tape-root", type=Path)
    parser.add_argument("--session", choices=NXT_WINDOWS)
    args = parser.parse_args(argv)
    if not 1 <= args.limit <= MAX_PLANS:
        parser.error(f"--limit 범위는 1–{MAX_PLANS}입니다")
    if args.replay:
        if args.confirm or not all((args.plan, args.tape_root, args.session)):
            parser.error("--replay에는 --plan, --tape-root, --session이 필요합니다")
        replay_file(args)
        return 0
    return asyncio.run(once(args))


if __name__ == "__main__":
    raise SystemExit(main())
