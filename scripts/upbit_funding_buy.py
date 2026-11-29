"""Operator-confirmed, single-host Upbit funding buy runner."""

from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import os
import signal
import sqlite3
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from pathlib import Path
from time import monotonic
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from app.core.upbit_tick import is_on_upbit_krw_tick
from app.services.upbit_exec_candidates.public_book import fetch_orderbooks

MARKETS = frozenset({"KRW-USDT", "KRW-BTC", "KRW-ETH"})
MAX_TOTAL = Decimal("1000000")
ASK_MULTIPLIER = Decimal("1.005")
MAX_DURATION = timedelta(hours=24)
CROSS_WINDOW = timedelta(minutes=10)
REPRICE_SECONDS = 10
REPRICE_BUDGET = 12
MAX_BOOK_AGE = timedelta(seconds=5)
VOLUME_STEP = Decimal("0.00000001")
STATE = Path.home() / ".local" / "state" / "auto_trader" / "upbit_funding_buy"


def now() -> datetime:
    return datetime.now(UTC)


def encode(value: object) -> str:
    return json.dumps(value, default=str, sort_keys=True)


def number(value: object) -> Decimal:
    try:
        result = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("invalid_decimal") from exc
    if not result.is_finite() or not 0 <= result <= Decimal("1e15"):
        raise ValueError("invalid_decimal")
    return result


@dataclass(frozen=True)
class Policy:
    market: str
    total_krw: Decimal
    max_price: Decimal
    deadline: datetime
    target_qty: Decimal
    mode: str

    @classmethod
    def read(cls, path: Path) -> Policy:
        data = json.loads(path.read_text(), parse_float=Decimal)
        if set(data) != {
            "market",
            "total_krw",
            "max_price",
            "deadline_kst",
            "target_qty",
            "mode",
        }:
            raise ValueError("invalid_policy_fields")
        market = data["market"]
        total = number(data["total_krw"])
        price = number(data["max_price"])
        quantity = number(data["target_qty"])
        mode = data["mode"]
        if mode not in ("top_up", "new"):
            raise ValueError("invalid_mode")
        if not quantity or quantity % VOLUME_STEP:
            raise ValueError("invalid_target_qty")
        deadline = datetime.fromisoformat(data["deadline_kst"])
        kst = ZoneInfo("Asia/Seoul")
        if deadline.utcoffset() != timedelta(hours=9):
            raise ValueError("deadline_requires_kst_offset")
        if market not in MARKETS or not 0 < total <= MAX_TOTAL or price <= 0:
            raise ValueError("policy_caps")
        if not timedelta(0) < deadline - now() <= MAX_DURATION:
            raise ValueError("deadline_cap")
        return cls(
            market,
            total.normalize(),
            price.normalize(),
            deadline.astimezone(kst),
            quantity.normalize(),
            mode,
        )


@dataclass(frozen=True)
class OrderTerms:
    balance: Decimal
    minimum: Decimal
    fee_rate: Decimal

    @classmethod
    async def read(cls, market: str) -> OrderTerms:
        from app.services.brokers.upbit.client import order_chance

        chance = await order_chance(market)
        base = chance["ask_account"]
        if base["currency"] != market.split("-", 1)[1]:
            raise ValueError("base_currency_mismatch")
        balance = number(base["balance"]) + number(base["locked"])
        minimum = number(chance["market"]["bid"]["min_total"])
        fee_rate = max(number(chance[key]) for key in ("bid_fee", "maker_bid_fee"))
        if minimum <= 0 or fee_rate >= 1:
            raise ValueError("invalid_order_chance")
        return cls(balance, minimum, fee_rate)

    def quantity_to_acquire(self, policy: Policy) -> Decimal:
        balance_credit = self.balance if policy.mode == "top_up" else Decimal(0)
        return max(Decimal(0), policy.target_qty - balance_credit).quantize(
            VOLUME_STEP, rounding=ROUND_DOWN
        )

    def order_volume(
        self, quantity: Decimal, budget: Decimal, price: Decimal
    ) -> Decimal:
        affordable = max(Decimal(0), budget) / ((1 + self.fee_rate) * price)
        return min(quantity, affordable).quantize(VOLUME_STEP, rounding=ROUND_DOWN)


@dataclass(frozen=True)
class Book:
    bid: Decimal
    ask: Decimal
    received_at: datetime
    exchange_at: datetime
    source: str

    @classmethod
    def parse(cls, row: dict, received: datetime, source: str) -> Book:
        top = row["orderbook_units"][0]
        bid = number(top["bid_price"])
        ask = number(top["ask_price"])
        exchange = datetime.fromtimestamp(int(row["timestamp"]) / 1000, UTC)
        book = cls(bid, ask, received, exchange, source)
        if not 0 < bid < ask or not book.fresh():
            raise ValueError("invalid_or_stale_book")
        return book

    def fresh(self) -> bool:
        current = now()
        return (
            timedelta(0) <= current - self.received_at <= MAX_BOOK_AGE
            and -timedelta(seconds=1) <= current - self.exchange_at <= MAX_BOOK_AGE
        )


class Books:
    def __init__(self, market: str):
        self.market = market
        self.latest: Book | None = None

    async def read(self, *, rest: bool = False) -> Book:
        if not rest and self.latest is not None and self.latest.fresh():
            return self.latest
        rows, _ = await fetch_orderbooks([self.market])
        if self.market not in rows:
            raise ValueError("book_unavailable")
        row, received = rows[self.market]
        return Book.parse(row, received, "rest")

    async def stream(self) -> None:
        from websockets.asyncio.client import connect

        from app.services.upbit_market_websocket import UPBIT_PUBLIC_WS_URL

        try:
            async with connect(
                UPBIT_PUBLIC_WS_URL, open_timeout=5, close_timeout=1
            ) as ws:
                await ws.send(
                    encode(
                        [
                            {"ticket": str(uuid4())},
                            {"type": "orderbook", "codes": [self.market]},
                            {"format": "DEFAULT"},
                        ]
                    )
                )
                async for message in ws:
                    received = now()
                    try:
                        row = json.loads(message, parse_float=Decimal)
                        if (
                            row.get("code") != self.market
                            or row.get("type") != "orderbook"
                        ):
                            continue
                        book = Book.parse(row, received, "websocket")
                    except (
                        ValueError,
                        TypeError,
                        KeyError,
                        IndexError,
                        ArithmeticError,
                    ):
                        continue
                    if (
                        self.latest is None
                        or book.exchange_at >= self.latest.exchange_at
                    ):
                        self.latest = book
        except Exception:
            self.latest = None  # REST remains available.


class Journal:
    def __init__(self, path: Path):
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY, kind TEXT NOT NULL, body TEXT NOT NULL,
                claim TEXT, at TEXT NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS one_send ON events(claim) WHERE kind='claim';
            CREATE TRIGGER IF NOT EXISTS no_update BEFORE UPDATE ON events
                BEGIN SELECT RAISE(ABORT, 'append only'); END;
            CREATE TRIGGER IF NOT EXISTS no_delete BEFORE DELETE ON events
                BEGIN SELECT RAISE(ABORT, 'append only'); END;
        """)

    def add(self, kind: str, *, claim: str | None = None, **body: object) -> None:
        with self.db:
            self.db.execute(
                "INSERT INTO events(kind, body, claim, at) VALUES (?, ?, ?, ?)",
                (kind, encode(body), claim, now().isoformat()),
            )

    def start(
        self,
        policy: Policy,
        account: str,
        book: Book,
        *,
        balance: Decimal,
        quantity_to_acquire: Decimal,
        cross_before_deadline: bool,
    ) -> None:
        unresolved = self.db.execute("""
            SELECT 1 FROM events c WHERE c.kind='claim' AND NOT EXISTS (
                SELECT 1 FROM events e WHERE e.claim=c.claim
                AND e.kind IN ('terminal', 'not_sent')
            ) LIMIT 1
        """).fetchone()
        if unresolved:
            raise ValueError("unresolved_prior_claim")
        policy_data = encode(asdict(policy))
        seen = self.db.execute(
            "SELECT 1 FROM events WHERE kind='start' AND json_extract(body, '$.policy')=?",
            (policy_data,),
        ).fetchone()
        if seen:
            raise ValueError("policy_already_started")
        self.add(
            "start",
            policy=policy_data,
            account_ref=account,
            book=asdict(book),
            starting_balance=balance,
            quantity_to_acquire=quantity_to_acquire,
            cross_before_deadline=cross_before_deadline,
        )


@dataclass(frozen=True)
class Claim:
    key: str
    price: Decimal
    volume: Decimal
    uuid: str | None = None


@dataclass(frozen=True)
class Evidence:
    state: str
    qty: Decimal
    funds: Decimal
    fee: Decimal
    fills: list[dict[str, str]]


def evidence(row: dict, policy: Policy, claim: Claim) -> Evidence:
    if (
        row["uuid"] != claim.uuid
        or row["market"] != policy.market
        or row["side"] != "bid"
        or row["ord_type"] != "limit"
        or number(row["price"]) != claim.price
        or number(row["volume"]) != claim.volume
        or row.get("identifier", claim.key) != claim.key
        or row["state"] not in {"wait", "done", "cancel"}
    ):
        raise ValueError("order_evidence_mismatch")
    fills = []
    quantity = funds = Decimal(0)
    seen: set[str] = set()
    for trade in row["trades"]:
        trade_id = str(UUID(trade["uuid"]))
        price, volume, amount = map(
            number, (trade["price"], trade["volume"], trade["funds"])
        )
        if (
            trade_id in seen
            or not 0 < price <= claim.price
            or volume <= 0
            or amount != price * volume
        ):
            raise ValueError("fill_evidence_mismatch")
        seen.add(trade_id)
        quantity += volume
        funds += amount
        fills.append(
            {
                "uuid": trade_id,
                "price": str(price),
                "qty": str(volume),
                "funds": str(amount),
            }
        )
    if quantity != number(row["executed_volume"]) or quantity > claim.volume:
        raise ValueError("fill_quantity_mismatch")
    return Evidence(row["state"], quantity, funds, number(row["paid_fee"]), fills)


def target(
    policy: Policy,
    book: Book,
    claim: Claim | None,
    current: datetime,
    *,
    cross_before_deadline: bool = False,
) -> Decimal | None:
    crossing = (
        cross_before_deadline
        and timedelta(0) < policy.deadline - current <= CROSS_WINDOW
        and book.ask <= policy.max_price
    )
    if crossing and (claim is None or claim.price < book.ask):
        return book.ask
    if book.bid <= policy.max_price and (claim is None or claim.price < book.bid):
        return book.bid
    return None


def live_enabled() -> bool:
    return os.environ.get("UPBIT_FUNDING_BUY_ENABLED") == "true"


class Runner:
    def __init__(
        self,
        policy: Policy,
        books: Books,
        journal: Journal,
        account: str,
        *,
        cross_before_deadline: bool = False,
    ):
        self.stopping = False
        self.policy = policy
        self.books = books
        self.journal = journal
        self.account = account
        self.cross_before_deadline = cross_before_deadline
        self.working_evidence: Evidence | None = None
        self.claim: Claim | None = None
        self.qty = self.funds = self.fee = Decimal(0)

    @property
    def remaining(self) -> Decimal:
        return self.policy.total_krw - self.funds - self.fee

    def check_account(self) -> None:
        from app.services.strategy_sleeves.account_binding import (
            configured_upbit_account_ref,
        )

        if not live_enabled() or configured_upbit_account_ref() != self.account:
            raise ValueError("live_gate_or_account_mismatch")

    def stop_reason(self, goal: Decimal) -> str | None:
        if self.stopping:
            return "signal"
        if (STATE / "kill").exists():
            return "kill"
        if now() >= self.policy.deadline:
            return "deadline"
        if self.qty >= goal:
            return "target_reached"
        if self.remaining <= 0:
            return "budget_exhausted"
        return None

    async def refresh(self) -> None:
        from app.services.brokers.upbit.orders import (
            fetch_order_by_identifier,
            fetch_order_detail,
        )

        if self.claim is None:
            return
        self.check_account()
        claim = self.claim
        if claim.uuid is None:
            found = await fetch_order_by_identifier(claim.key)
            if found.get("identifier") != claim.key:
                raise ValueError("identifier_unproven")
            claim = Claim(
                claim.key, claim.price, claim.volume, str(UUID(found["uuid"]))
            )
            self.claim = claim
            self.journal.add("identified", claim=claim.key, uuid=claim.uuid)
        result = evidence(await fetch_order_detail(claim.uuid), self.policy, claim)
        terminal = result.state in {"done", "cancel"}
        self.journal.add(
            "terminal" if terminal else "observed",
            claim=claim.key,
            uuid=claim.uuid,
            **asdict(result),
        )
        self.working_evidence = None if terminal else result
        if terminal:
            self.qty += result.qty
            self.funds += result.funds
            self.fee += result.fee
            self.claim = None

    async def cancel(self, *, cleanup: bool = False) -> None:
        from app.services.brokers.upbit.orders import cancel_orders

        if not cleanup or self.claim is None or self.claim.uuid is None:
            await self.refresh()
        claim = self.claim
        if claim is None:
            return
        if claim.uuid is None:
            raise ValueError("cancel_uuid_unproven")
        self.check_account()

        async def fence() -> None:
            self.check_account()
            self.journal.add("cancel_attempt", claim=claim.key, uuid=claim.uuid)

        rows = await cancel_orders([claim.uuid], pre_send_hook=fence)
        result = rows[0] if rows else {}
        self.journal.add(
            "cancel_result",
            claim=claim.key,
            uuid=claim.uuid,
            acknowledged=result.get("uuid") == claim.uuid and "error" not in result,
        )
        await self.refresh()
        if self.claim is not None:
            raise ValueError("cancel_terminal_unproven")

    async def run(self, arrival: Book, *, confirm: bool) -> dict:
        from app.mcp_server.tooling.crypto_prevalidated_wire import (
            PrevalidatedCryptoWire,
        )
        from app.mcp_server.tooling.order_execution import _place_order_impl
        from app.services.brokers.upbit.client import (
            fetch_multiple_current_prices,
        )

        if confirm is not True:
            raise ValueError("confirmation_required")
        self.check_account()
        terms = await OrderTerms.read(self.policy.market)
        self.check_account()
        goal = terms.quantity_to_acquire(self.policy)
        self.journal.start(
            self.policy,
            self.account,
            arrival,
            balance=terms.balance,
            quantity_to_acquire=goal,
            cross_before_deadline=self.cross_before_deadline,
        )
        reason = "stopped"
        failed = False
        attempts = replacements = 0
        next_attempt = 0.0
        last_send = float("-inf")
        try:
            while (reason := self.stop_reason(goal)) is None:
                await self.refresh()
                if reason := self.stop_reason(goal):
                    break
                book = await self.books.read()
                if book.bid > self.policy.max_price:
                    self.journal.add("price_cap", book=asdict(book))
                    reason = "price_cap"
                    break
                price = target(
                    self.policy,
                    book,
                    self.claim,
                    now(),
                    cross_before_deadline=self.cross_before_deadline,
                )
                if price is None or monotonic() < max(
                    next_attempt, last_send + REPRICE_SECONDS
                ):
                    self.journal.add("hold", book=asdict(book))
                    await asyncio.sleep(1)
                    continue
                if replacements >= REPRICE_BUDGET:
                    reason = "reprice_budget"
                    break
                next_attempt = monotonic() + REPRICE_SECONDS
                last = (
                    await fetch_multiple_current_prices(
                        [self.policy.market], use_cache=False
                    )
                ).get(self.policy.market)
                if last is None or price > number(last):
                    self.journal.add(
                        "refused",
                        book=asdict(book),
                        price=price,
                        last_trade=last,
                        reason="last_trade_unavailable"
                        if last is None
                        else "above_last_trade",
                    )
                    if (
                        self.claim is not None
                        or last is None
                        or book.bid > min(self.policy.max_price, number(last))
                    ):
                        continue
                    price = book.bid
                if not is_on_upbit_krw_tick(price):
                    self.journal.add(
                        "refused",
                        book=asdict(book),
                        price=price,
                        last_trade=last,
                        reason="invalid_tick",
                    )
                    continue

                def order_args(price: Decimal) -> tuple[dict, Decimal]:
                    volume = terms.order_volume(goal - self.qty, self.remaining, price)
                    return {
                        "symbol": self.policy.market,
                        "market": "crypto",
                        "side": "buy",
                        "order_type": "limit",
                        "quantity": float(volume),
                        "price": float(price),
                        "thesis": "Operator-confirmed Upbit funding buy policy",
                        "strategy": "upbit_funding_buy",
                        "prevalidated_wire": PrevalidatedCryptoWire(
                            price_krw=price, volume=volume
                        ),
                    }, volume

                args, volume = order_args(price)
                if volume * price < terms.minimum:
                    reason = (
                        self.stop_reason(goal)
                        or "remaining_budget_or_quantity_below_minimum"
                    )
                    break
                preview = await _place_order_impl(**args, dry_run=True)
                if (
                    preview.get("success") is not True
                    or preview.get("error")
                    or not preview.get("approval_hash")
                ):
                    self.journal.add(
                        "refused",
                        book=asdict(book),
                        price=price,
                        last_trade=last,
                        reason="existing_validation_refused",
                    )
                    continue
                if self.claim is not None:
                    await self.cancel()
                    replacements += 1
                    args, volume = order_args(price)
                    if volume * price < terms.minimum:
                        reason = (
                            self.stop_reason(goal)
                            or "remaining_budget_or_quantity_below_minimum"
                        )
                        break
                    preview = await _place_order_impl(**args, dry_run=True)
                if (
                    preview.get("success") is not True
                    or preview.get("error")
                    or not preview.get("approval_hash")
                ):
                    self.journal.add(
                        "refused",
                        book=asdict(book),
                        price=price,
                        last_trade=last,
                        reason="existing_validation_refused_after_cancel",
                    )
                    continue
                if self.stop_reason(goal) or not book.fresh():
                    continue

                key = str(uuid4())
                candidate = Claim(key, price, volume)
                self.journal.add(
                    "claim",
                    claim=key,
                    book=asdict(book),
                    price=price,
                    volume=volume,
                    last_trade=last,
                )
                self.claim = candidate
                passed = False

                async def fence(book: Book = book) -> None:
                    nonlocal passed, last_send
                    self.check_account()
                    if passed or self.stop_reason(goal) or not book.fresh():
                        from app.services.brokers.kis.pre_send import (
                            PreSendFreshnessError,
                        )

                        raise PreSendFreshnessError(("funding_send_fence",))
                    passed = True
                    last_send = monotonic()

                try:
                    outcome = await _place_order_impl(
                        **args,
                        dry_run=False,
                        approval_hash=preview["approval_hash"],
                        client_order_id=key,
                        pre_send_hook=fence,
                    )
                    if not passed:
                        self.journal.add(
                            "refused",
                            claim=key,
                            book=asdict(book),
                            price=price,
                            last_trade=last,
                            reason="existing_live_validation_refused",
                        )
                    elif outcome.get("broker_status") != "accepted":
                        raise ValueError("submit_acceptance_unproven")
                finally:
                    if not passed:
                        self.journal.add(
                            "not_sent", claim=key, book=asdict(book), last_trade=last
                        )
                        self.claim = None
                attempts += 1
                await self.refresh()
        except Exception as exc:
            failed = True
            reason = "order_state_uncertain" if self.claim else type(exc).__name__
            self.journal.add(
                "stopped_on_error", reason=reason, error=type(exc).__name__
            )
        finally:
            if self.claim is not None:
                try:
                    await self.cancel(cleanup=True)
                except Exception as exc:
                    self.journal.add(
                        "cleanup_unresolved",
                        claim=self.claim.key,
                        error=type(exc).__name__,
                    )
            mid = (arrival.ask + arrival.bid) / 2
            observed = self.working_evidence
            acquired = self.qty + (observed.qty if observed else 0)
            spent = self.funds + (observed.funds if observed else 0)
            fee = self.fee + (observed.fee if observed else 0)
            average = spent / acquired if acquired else None
            summary = {
                "reason": reason,
                "failed": failed,
                "attempts": attempts,
                "replacements": replacements,
                "starting_balance": terms.balance,
                "quantity_to_acquire": goal,
                "acquired_qty": acquired,
                "remaining_qty": max(Decimal(0), goal - acquired),
                "quantities_final": self.claim is None,
                "funds": spent,
                "fee": fee,
                "remaining_krw": None if self.claim else self.remaining,
                "unresolved_claim": self.claim.key if self.claim else None,
                "arrival_mid_bps": None
                if average is None
                else (average / mid - 1) * 10000,
                "arrival_ask_bps": None
                if average is None
                else (average / arrival.ask - 1) * 10000,
            }
            self.journal.add("summary", **summary)
        return summary


async def run(args: argparse.Namespace) -> int:
    policy = Policy.read(args.policy)
    books = Books(policy.market)
    arrival = await books.read(rest=True)
    if policy.max_price > arrival.ask * ASK_MULTIPLIER:
        raise ValueError("arrival_ask_cap")
    if not args.confirm:
        terms = await OrderTerms.read(policy.market)
        goal = terms.quantity_to_acquire(policy)
        book = arrival if arrival.fresh() else await books.read(rest=True)
        price = target(
            policy,
            book,
            None,
            now(),
            cross_before_deadline=args.cross_before_deadline,
        )
        if price is not None and price == book.ask and goal:
            from app.services.brokers.upbit.client import fetch_multiple_current_prices

            last = (
                await fetch_multiple_current_prices([policy.market], use_cache=False)
            ).get(policy.market)
            if last is None or price > number(last):
                price = (
                    book.bid if last is not None and book.bid <= number(last) else None
                )
        if price is not None and (not book.fresh() or not is_on_upbit_krw_tick(price)):
            price = None
        volume = (
            terms.order_volume(goal, policy.total_krw, price)
            if price is not None
            else Decimal(0)
        )
        first_order = None
        fee = Decimal(0)
        if price is not None and volume * price >= terms.minimum:
            fee = volume * price * terms.fee_rate
            first_order = {
                "side": "buy",
                "type": "limit",
                "price": price,
                "volume": volume,
            }
        print(
            encode(
                {
                    "dry_run": True,
                    "book": asdict(book),
                    "policy": asdict(policy),
                    "current_balance": terms.balance,
                    "quantity_to_acquire": goal,
                    "expected_quantity": volume if first_order else Decimal(0),
                    "estimated_fee_krw": fee,
                    "estimated_total_krw": volume * price + fee
                    if first_order
                    else Decimal(0),
                    "first_order": first_order,
                    "cross_before_deadline": args.cross_before_deadline,
                    "live_env_enabled": live_enabled(),
                    "killed": (STATE / "kill").exists(),
                }
            )
        )
        return 0
    if not live_enabled():
        raise ValueError("UPBIT_FUNDING_BUY_ENABLED_required")

    from app.services.strategy_sleeves.account_binding import (
        configured_upbit_account_ref,
    )

    account = configured_upbit_account_ref()
    if not account or (STATE / "kill").exists():
        raise ValueError("account_unbound_or_killed")
    STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (STATE / "run.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        journal = Journal(STATE / "journal.sqlite3")
        stream = asyncio.create_task(books.stream())
        try:
            runner = Runner(
                policy,
                books,
                journal,
                account,
                cross_before_deadline=args.cross_before_deadline,
            )
            loop = asyncio.get_running_loop()
            for signum in (signal.SIGINT, signal.SIGTERM):
                loop.add_signal_handler(signum, setattr, runner, "stopping", True)
            try:
                summary = await runner.run(arrival, confirm=args.confirm)
            finally:
                for signum in (signal.SIGINT, signal.SIGTERM):
                    loop.remove_signal_handler(signum)
            print(encode(summary))
            return int(bool(summary["failed"] or summary["unresolved_claim"]))
        finally:
            stream.cancel()
            await asyncio.gather(stream, return_exceptions=True)
            journal.db.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("run")
    command.add_argument("--policy", type=Path, required=True)
    command.add_argument("--confirm", action="store_true")
    command.add_argument("--cross-before-deadline", action="store_true")
    commands.add_parser("status")
    commands.add_parser("kill")
    args = parser.parse_args()
    try:
        if args.command == "run":
            return asyncio.run(run(args))
        if args.command == "kill":
            STATE.mkdir(mode=0o700, parents=True, exist_ok=True)
            (STATE / "kill").touch(mode=0o600, exist_ok=True)
        path = STATE / "journal.sqlite3"
        rows = []
        if path.exists():
            with sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True) as db:
                rows = db.execute(
                    "SELECT at, kind, claim, body FROM events ORDER BY id DESC LIMIT 20"
                ).fetchall()
        print(encode({"killed": (STATE / "kill").exists(), "recent_events": rows}))
        return 0
    except Exception as exc:
        print(encode({"error": type(exc).__name__}))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
