"""Earnings-release events from two providers, normalized to one shape (pure).

Benzinga earnings (`GET /api/v2.1/calendar/earnings`) carry a date and a time.
The live payload shape is a clock time (for example ``"16:00:00"``, Apple's
after-close release). Older/documented codes ``bmo``/``amc``/``dmh`` are
accepted too. The clock is read as America/New_York (see the README:
the assumption is checked by the provider table against SEC acceptance times).

SEC EDGAR 8-K item 2.02 filings carry an ISO-8601 UTC ``acceptanceDateTime``,
which is the only event time in this study that is a real timestamp.

A usable event has a ``known_at`` instant (UTC): the moment the release is
treated as public. Events without one are kept and counted with a closed
reason, never dropped silently.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time

from app.core.symbol import to_db_symbol

from .constants import (
    AMC_KNOWN_AT,
    BMO_KNOWN_AT,
    ET,
    REGULAR_CLOSE,
    REGULAR_OPEN,
    SEC_FORM,
    SEC_ITEM,
)
from .sessions import et_instant

PROVIDER_BENZINGA = "benzinga"
PROVIDER_SEC = "sec_8k_2_02"

_CLOCK_RE = re.compile(r"^(\d{2}):(\d{2})(?::(\d{2}))?$")

REASON_TIME_UNKNOWN = "time_unknown"
REASON_TIME_INTRADAY_CODE = "dmh_intraday"
REASON_TIME_UNPARSEABLE = "time_unparseable"
REASON_ACCEPTANCE_UNPARSEABLE = "acceptance_unparseable"
REASON_DATE_UNPARSEABLE = "date_unparseable"


@dataclass(frozen=True)
class EarningsEvent:
    provider: str
    symbol: str
    provider_id: str
    event_date: date | None  # provider's date (Benzinga) or ET date of acceptance (SEC)
    known_at: datetime | None  # UTC; None when no usable release instant
    reason: str | None  # closed exclusion reason when known_at is None
    time_class: str  # premarket | after_close | intraday | unknown
    first_seen_at: datetime | None  # Benzinga: first snapshot carrying the event
    revisions: int  # Benzinga: distinct (date, time) values seen minus one

    @property
    def usable(self) -> bool:
        return self.known_at is not None


def classify_et_time(known_at: datetime) -> str:
    """Time class of a UTC instant on the ET clock (regular session boundaries)."""
    local = known_at.astimezone(ET).time()
    if local < REGULAR_OPEN:
        return "premarket"
    if local >= REGULAR_CLOSE:
        return "after_close"
    return "intraday"


def parse_utc(value: object) -> datetime | None:
    """Parse an ISO-8601 timestamp with an explicit offset into aware UTC."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC)


def _parse_clock(text: str) -> time | None:
    match = _CLOCK_RE.match(text.strip())
    if match is None:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    second = int(match.group(3) or 0)
    if hour > 23 or minute > 59 or second > 59:
        return None
    return time(hour, minute, second)


def benzinga_known_at(
    event_date: date, raw_time: object
) -> tuple[datetime | None, str | None]:
    """Known-at instant for a Benzinga release time, or a closed reason."""
    text = raw_time.strip().lower() if isinstance(raw_time, str) else ""
    if not text:
        return None, REASON_TIME_UNKNOWN
    if text == "bmo":
        return et_instant(event_date, BMO_KNOWN_AT), None
    if text == "amc":
        return et_instant(event_date, AMC_KNOWN_AT), None
    if text == "dmh":
        return None, REASON_TIME_INTRADAY_CODE
    clock = _parse_clock(text)
    if clock is None:
        return None, REASON_TIME_UNPARSEABLE
    return et_instant(event_date, clock), None


def _benzinga_date(raw: object) -> date | None:
    if not isinstance(raw, str):
        return None
    try:
        return date.fromisoformat(raw.strip())
    except ValueError:
        return None


def benzinga_events(
    doc: Mapping[str, object],
    *,
    universe: set[str] | None = None,
) -> list[EarningsEvent]:
    """Benzinga earnings events from a snapshot document.

    `doc` is the `fetch` output: ``{"snapshots": [{"fetched_at", "rows"}, ...]}``.
    One event per Benzinga ``id`` (or ``symbol|date`` when ``id`` is absent).
    Its final values are the last snapshot's; ``first_seen_at`` is the earliest
    snapshot carrying it, an upper bound on when the provider knew it.
    """
    snapshots = doc.get("snapshots")
    if not isinstance(snapshots, list):
        raise ValueError("benzinga document needs a 'snapshots' list")
    ordered = sorted(
        (snap for snap in snapshots if isinstance(snap, dict)),
        key=lambda s: str(s.get("fetched_at", "")),
    )
    seen: dict[str, dict[str, object]] = {}
    for snap in ordered:
        fetched_at = parse_utc(snap.get("fetched_at"))
        rows = snap.get("rows")
        if fetched_at is None or not isinstance(rows, list):
            raise ValueError("benzinga snapshot needs fetched_at and rows")
        for row in rows:
            if not isinstance(row, dict):
                continue
            ticker = row.get("ticker")
            if not isinstance(ticker, str) or not ticker.strip():
                continue
            symbol = to_db_symbol(ticker.strip()).upper()
            if universe is not None and symbol not in universe:
                continue
            event_date = _benzinga_date(row.get("date"))
            pid = str(row.get("id") or f"{symbol}|{row.get('date')}")
            state = seen.setdefault(
                pid,
                {
                    "symbol": symbol,
                    "first_seen_at": fetched_at,
                    "pairs": set(),
                },
            )
            state["last_row"] = row
            state["last_date"] = event_date
            pairs = state["pairs"]
            assert isinstance(pairs, set)
            pairs.add((str(row.get("date")), str(row.get("time"))))

    events: list[EarningsEvent] = []
    for pid, state in sorted(seen.items()):
        row = state["last_row"]
        assert isinstance(row, dict)
        event_date = state["last_date"]
        assert event_date is None or isinstance(event_date, date)
        pairs = state["pairs"]
        assert isinstance(pairs, set)
        first_seen = state["first_seen_at"]
        assert isinstance(first_seen, datetime)
        if event_date is None:
            known_at, reason = None, REASON_DATE_UNPARSEABLE
        else:
            known_at, reason = benzinga_known_at(event_date, row.get("time"))
        events.append(
            EarningsEvent(
                provider=PROVIDER_BENZINGA,
                symbol=str(state["symbol"]),
                provider_id=pid,
                event_date=event_date,
                known_at=known_at,
                reason=reason,
                time_class=classify_et_time(known_at) if known_at else "unknown",
                first_seen_at=first_seen,
                revisions=max(len(pairs) - 1, 0),
            )
        )
    return events


def sec_events(
    doc: Mapping[str, object],
    *,
    universe: set[str] | None = None,
) -> list[EarningsEvent]:
    """SEC 8-K item 2.02 filings from a fetch document.

    ``doc["filings"]`` rows: ``ticker``, ``form``, ``items`` (comma list),
    ``accessionNumber``, ``acceptanceDateTime``. Only ``SEC_FORM`` filings that
    list ``SEC_ITEM`` are kept.
    """
    filings = doc.get("filings")
    if not isinstance(filings, list):
        raise ValueError("sec document needs a 'filings' list")
    events: list[EarningsEvent] = []
    for row in filings:
        if not isinstance(row, dict) or row.get("form") != SEC_FORM:
            continue
        items = {part.strip() for part in str(row.get("items") or "").split(",")}
        if SEC_ITEM not in items:
            continue
        ticker = row.get("ticker")
        if not isinstance(ticker, str) or not ticker.strip():
            continue
        symbol = to_db_symbol(ticker.strip()).upper()
        if universe is not None and symbol not in universe:
            continue
        accession = str(row.get("accessionNumber") or "")
        accepted = parse_utc(row.get("acceptanceDateTime"))
        if accepted is None:
            events.append(
                EarningsEvent(
                    provider=PROVIDER_SEC,
                    symbol=symbol,
                    provider_id=accession,
                    event_date=None,
                    known_at=None,
                    reason=REASON_ACCEPTANCE_UNPARSEABLE,
                    time_class="unknown",
                    first_seen_at=None,
                    revisions=0,
                )
            )
            continue
        events.append(
            EarningsEvent(
                provider=PROVIDER_SEC,
                symbol=symbol,
                provider_id=accession,
                event_date=accepted.astimezone(ET).date(),
                known_at=accepted,
                reason=None,
                time_class=classify_et_time(accepted),
                first_seen_at=None,
                revisions=0,
            )
        )
    return sorted(events, key=lambda e: (e.symbol, e.provider_id))


def dedupe_by_session(
    mapped: Iterable[tuple[EarningsEvent, date | None]],
) -> dict[tuple[str, date], EarningsEvent]:
    """One event per (symbol, gap session): the earliest known release wins."""
    best: dict[tuple[str, date], EarningsEvent] = {}
    for event, session in mapped:
        if session is None or event.known_at is None:
            continue
        key = (event.symbol, session)
        current = best.get(key)
        if current is None or event.known_at < current.known_at:  # type: ignore[operator]
            best[key] = event
    return best
