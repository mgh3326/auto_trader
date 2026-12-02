"""KIS US daily-order history read that narrows until every partition fits one page.

hk 8026 split the window by KST day and then by side. hk 8059 goes further when a
(day, side) partition still needs a continuation page (page 2 keeps answering
SYDB0050): one query per symbol, and for a symbol that is still multi-page, one
narrow read per known order number (the hk 7472 single-page read — the
``first_page_terminal_match`` hook returns the one matching row from page one).

Completeness is relative to the symbol set, and the set is not enumerable from the
broker. It is therefore built from three explicit sources and every result names
them: the live order ledger for that day and side, the account's held symbols, and
the symbols visible on page one of the failing partition. A symbol that exists only
on page two of a multi-page partition, was never ordered through auto_trader and is
not held cannot be discovered; that residual gap is documented in the broker/ledger
contract. Anything that cannot be read in one page fails closed with the partition
named, and no partial rows are ever returned.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from app.core.symbol import to_db_symbol
from app.core.timezone import KST
from app.services.brokers.kis.client import KISClient
from app.services.brokers.kis.overseas_orders import (
    KISOverseasHistoryIncompleteError,
    KISOverseasHistoryUnprovableError,
)

logger = logging.getLogger(__name__)

NARROW_MAX_DAYS = 14
SIDE_PARTITIONS = ("01", "02")  # 01=sell, 02=buy
_LEDGER_SIDE = {"sell": "01", "buy": "02"}
_REASON = "narrowed_partition_incomplete"


def _norm_odno(value: object) -> str:
    return str(value or "").strip().lstrip("0")


@dataclass(frozen=True)
class PartitionHints:
    """Symbols and order numbers known for one (day, side) partition."""

    symbols: frozenset[str] = frozenset()
    orders: Mapping[str, frozenset[str]] = field(default_factory=dict)
    basis: tuple[str, ...] = ()


# (KST day YYYYMMDD, side 01|02) -> hints. May raise; that fails the partition closed.
HintsProvider = Callable[[str, str], Awaitable[PartitionHints]]


def _symbol_of(row: dict[str, Any]) -> str | None:
    raw = str(row.get("pdno") or row.get("PDNO") or "").strip()
    return to_db_symbol(raw) if raw else None


def _row_key(row: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    return tuple(sorted((str(k), str(v)) for k, v in row.items()))


def _single_order_match(order_no: str) -> Callable[[list[dict]], dict | None]:
    wanted = _norm_odno(order_no)

    def match(rows: list[dict]) -> dict | None:
        found: dict[tuple[tuple[str, str], ...], dict] = {}
        for row in rows:
            if _norm_odno(row.get("odno") or row.get("ODNO")) == wanted:
                found.setdefault(_row_key(row), row)
        # zero matches -> not on page one; >1 distinct rows -> ambiguous. Both
        # fall back to the normal restart path and end in a closed failure.
        return next(iter(found.values())) if len(found) == 1 else None

    return match


async def _read(
    kis: KISClient,
    start_date: str,
    end_date: str,
    side: str,
    max_pages: int,
    *,
    symbol: str = "%",
    first_page_terminal_match: Callable[[list[dict]], dict | None] | None = None,
) -> list[dict]:
    kwargs: dict[str, Any] = {}
    if first_page_terminal_match is not None:
        kwargs["first_page_terminal_match"] = first_page_terminal_match
    return (
        await kis.inquire_daily_order_overseas(
            start_date=start_date,
            end_date=end_date,
            symbol=symbol,
            exchange_code="NASD",
            side=side,
            max_pages=max_pages,
            **kwargs,
        )
        or []
    )


async def _read_by_symbol(
    kis: KISClient,
    day: str,
    side: str,
    max_pages: int,
    symbols: list[str],
    orders: Mapping[str, frozenset[str]],
    where: str,
) -> list[dict]:
    rows: list[dict] = []
    for symbol in symbols:
        try:
            rows.extend(await _read(kis, day, day, side, max_pages, symbol=symbol))
            continue
        except KISOverseasHistoryIncompleteError as exc:
            symbol_error = exc
        # Page-one rows say what exists but never prove the tail; only orders the
        # ledger knows about are what a per-order read must find.
        ledger_known = set(orders.get(symbol, ()))
        if not ledger_known:
            raise KISOverseasHistoryUnprovableError(
                _REASON, f"{where} symbol={symbol} orders=none"
            ) from symbol_error
        known = set(ledger_known)
        for row in symbol_error.first_page_rows:
            if _symbol_of(row) == symbol and _norm_odno(row.get("odno")):
                known.add(_norm_odno(row.get("odno")))
        logger.warning(
            "KIS US history %s symbol=%s still multi-page; reading %d order(s)",
            where,
            symbol,
            len(known),
        )
        for order_no in sorted(known):
            try:
                rows.extend(
                    await _read(
                        kis,
                        day,
                        day,
                        side,
                        max_pages,
                        symbol=symbol,
                        first_page_terminal_match=_single_order_match(order_no),
                    )
                )
            except KISOverseasHistoryIncompleteError as exc:
                raise KISOverseasHistoryUnprovableError(
                    _REASON, f"{where} symbol={symbol} order={order_no}"
                ) from exc
    return rows


async def _narrow_partition(
    kis: KISClient,
    day: str,
    side: str,
    max_pages: int,
    page_one_rows: list[dict],
    hints_provider: HintsProvider | None,
    window: str,
) -> list[dict]:
    where = f"window={window} day={day} side={side}"
    if hints_provider is None:
        raise KISOverseasHistoryUnprovableError(_REASON, f"{where} no_hints_provider")
    try:
        hints = await hints_provider(day, side)
    except Exception as exc:  # noqa: BLE001 - any hint failure fails closed
        raise KISOverseasHistoryUnprovableError(
            _REASON, f"{where} hints_unavailable={type(exc).__name__}"
        ) from exc

    symbols = set(hints.symbols)
    for row in page_one_rows:
        symbol = _symbol_of(row)
        if symbol is not None:
            symbols.add(symbol)
    if not symbols:
        raise KISOverseasHistoryUnprovableError(_REASON, f"{where} no_symbol_hints")

    ordered = sorted(symbols)
    logger.warning(
        "KIS US history %s incomplete; narrowing to %d symbol partition(s) (basis=%s)",
        where,
        len(ordered),
        ",".join(hints.basis) or "page_one",
    )
    return await _read_by_symbol(
        kis, day, side, max_pages, ordered, hints.orders, where
    )


async def collect_overseas_history(
    kis: KISClient,
    start_kst: datetime,
    end_kst: datetime,
    max_pages: int,
    hints_provider: HintsProvider | None = None,
) -> list[dict]:
    """Read the whole US window, narrowing only when a read is incomplete.

    Order of attempts: the whole window (unchanged behaviour); on the typed
    continuation-SYDB0050 failure, one query per KST day; for a day that still
    fails, one per side; for a (day, side) that still fails, one per symbol; for
    a symbol that still fails, one single-order read per known order number.
    Every partition must be read or the whole fetch fails closed with
    ``KISOverseasHistoryUnprovableError`` naming the partition — a partial read
    is never returned.
    """
    start_date = start_kst.strftime("%Y%m%d")
    end_date = end_kst.strftime("%Y%m%d")
    try:
        return await _read(kis, start_date, end_date, "00", max_pages)
    except KISOverseasHistoryIncompleteError as exc:
        wide_error = exc

    window = f"{start_date}~{end_date}"
    day_span = (end_kst.date() - start_kst.date()).days + 1
    if day_span > NARROW_MAX_DAYS:
        raise KISOverseasHistoryUnprovableError(
            "window_too_wide_to_partition",
            f"window={window} days={day_span} max={NARROW_MAX_DAYS}",
        ) from wide_error

    days = [
        (start_kst.date() + timedelta(days=offset)).strftime("%Y%m%d")
        for offset in range(day_span)
    ]
    logger.warning(
        "KIS US history wide read incomplete (%s); narrowing to %d day partition(s)",
        window,
        len(days),
    )
    rows: list[dict] = []
    for day in days:
        if len(days) > 1:
            try:
                rows.extend(await _read(kis, day, day, "00", max_pages))
                continue
            except KISOverseasHistoryIncompleteError:
                logger.warning(
                    "KIS US history day %s incomplete; narrowing to side partitions",
                    day,
                )
        for side in SIDE_PARTITIONS:
            try:
                rows.extend(await _read(kis, day, day, side, max_pages))
            except KISOverseasHistoryIncompleteError as exc:
                rows.extend(
                    await _narrow_partition(
                        kis,
                        day,
                        side,
                        max_pages,
                        exc.first_page_rows,
                        hints_provider,
                        window,
                    )
                )
    return rows


def ledger_hints_provider(
    kis: KISClient,
    start_kst: datetime,
    end_kst: datetime,
    *,
    session_factory: Callable[[], Any] | None = None,
) -> HintsProvider:
    """Hints from the live US order ledger (per day/side) plus held symbols.

    The ledger is read once for the window (±1 KST day, so a partition's symbol
    set is a superset of the orders dated that day), the holdings once per call.
    Any read failure raises, which fails the partition closed.
    """
    cache: dict[str, Any] = {}

    async def load() -> tuple[dict[tuple[str, str], list[tuple[str, str]]], set[str]]:
        if cache:
            return cache["ledger"], cache["held"]
        from sqlalchemy import select

        from app.core.db import AsyncSessionLocal
        from app.models.review import LiveOrderLedger

        factory = session_factory or AsyncSessionLocal
        lo = datetime.combine(
            (start_kst - timedelta(days=1)).date(), datetime.min.time(), tzinfo=KST
        )
        hi = datetime.combine(
            (end_kst + timedelta(days=2)).date(), datetime.min.time(), tzinfo=KST
        )
        async with factory() as db:
            result = await db.execute(
                select(
                    LiveOrderLedger.symbol,
                    LiveOrderLedger.side,
                    LiveOrderLedger.order_no,
                    LiveOrderLedger.trade_date,
                ).where(
                    LiveOrderLedger.broker == "kis",
                    LiveOrderLedger.account_scope == "kis_live",
                    LiveOrderLedger.market == "us",
                    LiveOrderLedger.trade_date >= lo,
                    LiveOrderLedger.trade_date < hi,
                )
            )
            ledger: dict[tuple[str, str], list[tuple[str, str]]] = {}
            for symbol, side, order_no, trade_date in result.all():
                side_code = _LEDGER_SIDE.get(str(side or "").lower())
                if side_code is None or trade_date is None or not symbol:
                    continue
                day = trade_date.astimezone(KST).date()
                for offset in (-1, 0, 1):  # a partition's day may be off by one
                    key = ((day - timedelta(days=offset)).strftime("%Y%m%d"), side_code)
                    ledger.setdefault(key, []).append(
                        (to_db_symbol(str(symbol)), _norm_odno(order_no))
                    )
        held: set[str] = set()
        for row in await kis.fetch_my_us_stocks() or []:
            raw = str(row.get("ovrs_pdno") or row.get("symbol") or "").strip()
            if raw:
                held.add(to_db_symbol(raw))
        cache["ledger"], cache["held"] = ledger, held
        return ledger, held

    async def provider(day: str, side: str) -> PartitionHints:
        ledger, held = await load()
        entries = ledger.get((day, side), [])
        orders: dict[str, set[str]] = {}
        for symbol, order_no in entries:
            if order_no:
                orders.setdefault(symbol, set()).add(order_no)
        return PartitionHints(
            symbols=frozenset({s for s, _ in entries} | held),
            orders={k: frozenset(v) for k, v in orders.items()},
            basis=("live_order_ledger", "held_symbols", "page_one"),
        )

    return provider
