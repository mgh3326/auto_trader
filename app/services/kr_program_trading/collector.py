"""Collect KR program-trading flows for one bizdate (hk 8035).

Each target (market x venue x period) is paged on its own. A target that is truncated or
whose rows were all malformed is reported as an error and contributes nothing to the
write; a target whose bizdate is simply absent is ``not_found`` and writes nothing.
Writes happen only after every target has been fetched, in one transaction.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any, Protocol

from app.services.kr_program_trading.client import (
    ALLOWED_MARKETS,
    ALLOWED_TRADE_TYPES,
    PAGE_SIZE,
    ProgramFetchError,
)
from app.services.kr_program_trading.rows import ProgramObservation, parse_page

DEFAULT_MAX_PAGES = 20
PERIODS: tuple[str, ...] = ("DATE", "TIME")


class ProgramClient(Protocol):
    """The only network surface the collector needs; tests pass recorded fixtures."""

    async def fetch_page(
        self,
        *,
        trade_type: str,
        market: str,
        bizdate: str,
        period_type: str,
        start_idx: int,
    ) -> dict[str, Any]: ...


@dataclass
class TargetResult:
    market: str
    venue: str
    period_type: str
    status: str  # ok | not_found | truncated | failed_rows | error
    pages: int = 0
    rows_seen: int = 0
    other_dates: int = 0
    observed: int = 0
    rejected: Counter[str] = field(default_factory=Counter)
    error_class: str | None = None
    observations: list[tuple[ProgramObservation, datetime]] = field(
        default_factory=list
    )

    def summary(self) -> dict[str, Any]:
        return {
            "market": self.market,
            "venue": self.venue,
            "period_type": self.period_type,
            "status": self.status,
            "pages": self.pages,
            "rows_seen": self.rows_seen,
            "other_dates": self.other_dates,
            "observed": self.observed,
            "rejected": dict(sorted(self.rejected.items())),
            "error_class": self.error_class,
        }


def _utc_now() -> datetime:
    return datetime.now(UTC)


async def fetch_target(
    client: ProgramClient,
    *,
    market: str,
    venue: str,
    period_type: str,
    bizdate: date,
    max_pages: int,
    clock: Callable[[], datetime] = _utc_now,
) -> TargetResult:
    """Page one target until its bizdate is passed, the list ends, or max_pages is hit."""
    result = TargetResult(
        market=market, venue=venue, period_type=period_type, status="ok"
    )
    compact = bizdate.strftime("%Y%m%d")
    seen: dict[tuple[str, str, date, str, str], str] = {}
    start_idx = 0
    try:
        while True:
            if result.pages >= max_pages:
                result.status = "truncated"
                break
            payload = await client.fetch_page(
                trade_type=venue,
                market=market,
                bizdate=compact,
                period_type=period_type,
                start_idx=start_idx,
            )
            received_at = clock()
            page = parse_page(
                payload,
                market=market,
                venue=venue,
                bizdate=bizdate,
                period_type=period_type,
            )
            result.pages += 1
            result.rows_seen += page.rows_seen
            result.other_dates += page.other_dates
            result.rejected.update(page.rejected)
            for observation in page.observations:
                previous = seen.get(observation.key)
                if previous is not None:
                    # Intraday pages can shift between requests, so the same row may
                    # appear twice. Identical content is the same observation; a
                    # conflicting value under one key is a fail-closed error.
                    if previous == observation.payload_sha256:
                        continue
                    raise ProgramFetchError("conflicting rows for one key across pages")
                seen[observation.key] = observation.payload_sha256
                result.observations.append((observation, received_at))
            if page.rows_seen == 0 or page.last is True:
                break
            if page.oldest_bizdate is not None and page.oldest_bizdate < bizdate:
                break
            start_idx += PAGE_SIZE
    except ProgramFetchError as exc:
        result.status = "error"
        result.error_class = type(exc).__name__
        result.observations.clear()
        return result
    result.observed = len(result.observations)
    if result.status == "truncated":
        result.observations.clear()
        result.observed = 0
    elif result.observed == 0:
        result.status = "failed_rows" if result.rejected else "not_found"
    return result


async def collect_bizdate(
    client: ProgramClient,
    *,
    bizdate: date,
    markets: Sequence[str] = ("KOSPI", "KOSDAQ"),
    venues: Sequence[str] = ("KRX", "NXT"),
    periods: Sequence[str] = PERIODS,
    max_pages: int = DEFAULT_MAX_PAGES,
    clock: Callable[[], datetime] = _utc_now,
) -> list[TargetResult]:
    for market in markets:
        if market not in ALLOWED_MARKETS:
            raise ValueError("unsupported market")
    for venue in venues:
        if venue not in ALLOWED_TRADE_TYPES:
            raise ValueError("unsupported venue")
    for period in periods:
        if period not in PERIODS:
            raise ValueError("unsupported period")
    results: list[TargetResult] = []
    for market in markets:
        for venue in venues:
            for period in periods:
                results.append(
                    await fetch_target(
                        client,
                        market=market,
                        venue=venue,
                        period_type=period,
                        bizdate=bizdate,
                        max_pages=max_pages,
                        clock=clock,
                    )
                )
    return results


def writable_observations(
    results: Sequence[TargetResult],
) -> list[tuple[ProgramObservation, datetime]]:
    """Only fully read targets are written; error and truncated targets contribute nothing."""
    out: list[tuple[ProgramObservation, datetime]] = []
    for result in results:
        if result.status in {"ok", "not_found"}:
            out.extend(result.observations)
    return out


def exit_code(results: Sequence[TargetResult]) -> int:
    failed = any(
        result.status in {"error", "truncated", "failed_rows"} for result in results
    )
    return 1 if failed else 0
