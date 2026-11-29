"""Pure assembly of one candidate snapshot (hk 7356).

Each row keeps three things apart:

* ``price`` — relative strength vs KRW-BTC and 24h traded value ranks. A rank is
  a sort key for watching, not an order priority.
* ``book`` — the public orderbook read at read time.
* ``events`` — market_event and exchange notices.

``executable`` is false when any closed reason applies. ``executable_on_book``
is the same judgement with event reasons left out, so a judgement that only an
event changed is visible as ``event_changed_judgement``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from app.services.upbit_exec_candidates import contracts as c
from app.services.upbit_exec_candidates.book import BookView
from app.services.upbit_exec_candidates.events import EventView, event_change
from app.services.upbit_exec_candidates.ranking import PriceScore


@dataclass(frozen=True, slots=True)
class CandidateRow:
    market: str
    price: PriceScore
    book: BookView
    events: EventView
    event_change: dict[str, object]

    @property
    def book_reasons(self) -> tuple[str, ...]:
        return tuple(r for r in c.BOOK_REASONS if r in self.book.reasons)

    @property
    def event_reasons(self) -> tuple[str, ...]:
        return tuple(r for r in c.EVENT_REASONS if r in self.events.reasons)

    @property
    def reasons(self) -> tuple[str, ...]:
        return self.book_reasons + self.event_reasons

    @property
    def executable(self) -> bool:
        return not self.reasons

    @property
    def executable_on_book(self) -> bool:
        return not self.book_reasons

    def as_dict(self) -> dict[str, object]:
        return {
            "market": self.market,
            "executable": self.executable,
            "reasons": list(self.reasons),
            "executable_on_book": self.executable_on_book,
            "event_changed_judgement": self.executable_on_book and not self.executable,
            "book_reasons": list(self.book_reasons),
            "event_reasons": list(self.event_reasons),
            "price": self.price.as_dict(),
            "book": self.book.as_dict(),
            "events": self.events.as_dict(),
            "event_change_since_previous": self.event_change,
        }


def assemble(
    *,
    candidates: list[str],
    scores: Mapping[str, PriceScore],
    books: Mapping[str, BookView],
    events: Mapping[str, EventView],
    previous_event_reasons: Mapping[str, list[str]] | None,
) -> list[CandidateRow]:
    rows = []
    for market in candidates:
        view = events[market]
        rows.append(
            CandidateRow(
                market=market,
                price=scores[market],
                book=books[market],
                events=view,
                event_change=event_change(
                    tuple(r for r in c.EVENT_REASONS if r in view.reasons),
                    previous_event_reasons,
                    market,
                ),
            )
        )
    return rows


def envelope(
    *,
    observed_at: datetime,
    anchor_at: datetime,
    rows: list[CandidateRow],
    universe_size: int,
    notice_feed: dict[str, object],
    benchmark_known: bool,
    warnings: list[str],
) -> dict[str, object]:
    return {
        "observed_at": observed_at.isoformat(),
        "anchor_at": anchor_at.isoformat(),
        "anchor_basis": "last closed one-minute bar start (UTC)",
        "params": c.params(),
        "rank_note": (
            "Strength and value ranks are sort keys for watching, not order "
            "priorities. Candidates are listed in market order."
        ),
        "universe_size": universe_size,
        "benchmark": {"market": c.BENCHMARK_MARKET, "known": benchmark_known},
        "notice_feed": notice_feed,
        "candidate_count": len(rows),
        "executable_count": sum(1 for row in rows if row.executable),
        "candidates": [row.as_dict() for row in rows],
        "warnings": warnings,
    }
