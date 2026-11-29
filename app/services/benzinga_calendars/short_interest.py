"""US short-interest collection: symbol selection, batching and the batch runner (hk 7289).

The record itself is normalized in :mod:`normalizers` (``_normalize_short_interest``)
and written by :func:`ingestion.ingest_benzinga_category_for_range` — the same
writer as every other Benzinga calendar category, so revisions, partitions and
``first_received_at`` follow the hk 6513 rules. This module only decides which
symbols to ask for, in what batches, and records what each batch did.

Symbols:

* The short-interest endpoint requires an explicit ``symbols`` list. The
  universe is the common stocks in ``us_symbol_universe`` (``is_active`` and
  ``is_common_stock`` both true; an unknown ``is_common_stock`` is excluded)
  plus the ETFs we trade (``SESSION_MINUTES_FIXED_SYMBOLS_US`` by default).
* Symbols are database dot form (``BRK.B``, see ``app/core/symbol.py``).
  Whether Benzinga accepts the dotted form is not verified here; a symbol the
  provider does not know simply has no row.

Batches:

* ``DEFAULT_BATCH_SIZE`` symbols per request. The provider's accepted maximum
  was not probed live in this change (no key in the build environment), so the
  default stays conservative and the first operator ``--commit`` is the check.
  A batch the provider refuses (HTTP 4xx/5xx) becomes failed partitions and the
  run exits non-zero; the other batches still run.

Nothing here imports a broker, order, ledger, approval or MCP module.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.symbol import is_upbit_market_symbol, to_db_symbol
from app.models.us_symbol_universe import USSymbolUniverse
from app.services.benzinga_calendars.client import BenzingaCalendarClient
from app.services.benzinga_calendars.ingestion import (
    ingest_benzinga_category_for_range,
)

CATEGORY = "short_interest"
DEFAULT_BATCH_SIZE = 50
MAX_BATCH_SIZE = 100
DEFAULT_WINDOW_DAYS = 200
DEFAULT_PAUSE_SECONDS = 1.0

# Database dot form for US tickers; the same shape as the us_symbol_universe
# rows and the normalized ``symbol`` of every US Benzinga row.
DB_SYMBOL_PATTERN = re.compile(r"^[A-Z][A-Z0-9]{0,9}(\.[A-Z0-9]{1,4})?$")


@dataclass(frozen=True)
class SymbolSelection:
    symbols: tuple[str, ...]
    rejected: tuple[str, ...]


def select_symbols(*groups: Iterable[str]) -> SymbolSelection:
    """Normalize, validate and de-duplicate symbols (order-preserving, pure).

    Each raw token goes through ``to_db_symbol`` (``-`` and ``/`` become ``.``)
    and must then match the US database form. Tokens that do not are returned
    in ``rejected`` rather than sent.
    """
    seen: dict[str, None] = {}
    rejected: list[str] = []
    for group in groups:
        for raw in group:
            text = (raw or "").strip()
            if not text:
                continue
            if is_upbit_market_symbol(text):
                # KRW-BTC would otherwise become KRW.BTC and pass the US shape.
                rejected.append(text)
                continue
            symbol = to_db_symbol(text.upper())
            if not DB_SYMBOL_PATTERN.fullmatch(symbol):
                rejected.append(text)
                continue
            seen.setdefault(symbol, None)
    return SymbolSelection(symbols=tuple(seen), rejected=tuple(rejected))


def build_batches(
    symbols: Sequence[str], batch_size: int = DEFAULT_BATCH_SIZE
) -> list[str]:
    """Comma-separated request batches of at most ``batch_size`` symbols (pure)."""
    if not 1 <= batch_size <= MAX_BATCH_SIZE:
        raise ValueError(f"batch_size must be between 1 and {MAX_BATCH_SIZE}")
    return [
        ",".join(symbols[start : start + batch_size])
        for start in range(0, len(symbols), batch_size)
    ]


def default_window(today: date, days: int = DEFAULT_WINDOW_DAYS) -> tuple[date, date]:
    """``days`` calendar days ending on ``today`` (inclusive, pure)."""
    if days < 1:
        raise ValueError("days must be at least 1")
    return today - timedelta(days=days - 1), today


async def load_common_stock_symbols(db: AsyncSession) -> list[str]:
    """Active common stocks from ``us_symbol_universe`` (read-only, sorted)."""
    statement = (
        select(USSymbolUniverse.symbol)
        .where(USSymbolUniverse.is_active.is_(True))
        .where(USSymbolUniverse.is_common_stock.is_(True))
        .order_by(USSymbolUniverse.symbol)
    )
    result = await db.execute(statement)
    return [str(symbol) for symbol in result.scalars().all()]


@dataclass
class BatchOutcome:
    index: int
    symbols: int
    status: str  # "ok" | "failed"
    events: int = 0
    succeeded_partitions: int = 0
    pending_partitions: int = 0
    failed_partitions: int = 0
    error_class: str | None = None


@dataclass
class RunSummary:
    batches: list[BatchOutcome] = field(default_factory=list)

    @property
    def failed_batches(self) -> list[int]:
        return [b.index for b in self.batches if b.status == "failed"]

    def as_dict(self) -> dict[str, Any]:
        return {
            "batches": len(self.batches),
            "failed_batches": self.failed_batches,
            "events": sum(b.events for b in self.batches),
            "pending_partitions": sum(b.pending_partitions for b in self.batches),
            "failed_partitions": sum(b.failed_partitions for b in self.batches),
            "outcomes": [
                {
                    "batch": b.index,
                    "symbols": b.symbols,
                    "status": b.status,
                    "events": b.events,
                    "error_class": b.error_class,
                }
                for b in self.batches
            ],
        }


SessionFactory = Callable[[], Any]


async def run_batches(
    *,
    batches: Sequence[str],
    from_date: date,
    to_date: date,
    client: BenzingaCalendarClient,
    session_factory: SessionFactory,
    pause_seconds: float = DEFAULT_PAUSE_SECONDS,
    sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
) -> RunSummary:
    """Ingest each batch in its own session; one failed batch never stops the rest.

    Only ``Exception`` is caught per batch, so cancellation still propagates.
    The error is recorded by class name alone — provider text can echo the
    request URL, and the token rides in the query string.
    """
    summary = RunSummary()
    for index, csv in enumerate(batches):
        if index and pause_seconds > 0:
            await sleep(pause_seconds)
        count = csv.count(",") + 1
        try:
            async with session_factory() as db:
                results = await ingest_benzinga_category_for_range(
                    db,
                    CATEGORY,
                    from_date,
                    to_date,
                    symbols=csv,
                    client=client,
                    skip_succeeded=False,
                )
        except Exception as exc:
            summary.batches.append(
                BatchOutcome(
                    index=index,
                    symbols=count,
                    status="failed",
                    error_class=type(exc).__name__,
                )
            )
            continue

        outcome = BatchOutcome(index=index, symbols=count, status="ok")
        for result in results:
            outcome.events += result.event_count
            if result.status == "succeeded":
                outcome.succeeded_partitions += 1
            elif result.status == "pending":
                outcome.pending_partitions += 1
            else:
                outcome.failed_partitions += 1
        if outcome.failed_partitions:
            outcome.status = "failed"
            outcome.error_class = "partition_failed"
        summary.batches.append(outcome)
    return summary


__all__ = [
    "CATEGORY",
    "DEFAULT_BATCH_SIZE",
    "DEFAULT_WINDOW_DAYS",
    "MAX_BATCH_SIZE",
    "BatchOutcome",
    "RunSummary",
    "SymbolSelection",
    "build_batches",
    "default_window",
    "load_common_stock_symbols",
    "run_batches",
    "select_symbols",
]
