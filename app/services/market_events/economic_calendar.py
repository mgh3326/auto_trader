"""Economic calendar from tvscreener into market_events (hk 7202).

Source: `tvscreener.get_economic_calendar` (tvscreener 0.8.2, `calendars.py`).
The library reads an anonymous public endpoint, so no key is needed. What this
module relies on, from the library's own code and README:

* ``start``/``end`` are **UTC days**, both inclusive (``_range``). A KST day is
  ``[D-1 15:00Z, D 15:00Z)``, so a KST window ``[from, to]`` is fetched as UTC
  days ``[from-1, to]`` and the rows are then filtered by their KST release date.
* ``countries`` is a comma-joined list, upper-cased. ``importance=None`` keeps
  every level; the library maps the endpoint's codes to "low" / "medium" /
  "high".
* The frame has ``date`` and ``reference_date`` as UTC datetimes; ``actual``,
  ``forecast`` and ``previous`` as float64 with NaN when absent; ``period`` and
  ``unit`` as text; ``id`` as text. ``actual`` stays empty until the release
  (library docstring). A live probe on 2026-11-29 returned 52 rows for
  KR/US/CN/JP/EU over two days, with ``importance`` ``low`` 37 and ``medium`` 15.

The library hands back floats, not the endpoint's raw JSON. The values are
converted to exact decimals with ``repr`` (the shortest string that round-trips
the float), which is exact for the provider's decimals at their written
precision. The raw release instant is kept as the library's ISO string.

Writes go only through :class:`MarketEventsRepository`. Each provider event is
keyed by ``source_event_id`` (the endpoint ``id``). The first observation is
revision 1. A later read whose content changed appends a revision with its own
observation time. An identical re-read writes nothing. The first-observed time
of each value (actual, forecast, previous) is kept in ``value_details``.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
from collections import Counter
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from app.core.timezone import today_kst
from app.models.market_events import MarketEventIngestionPartition
from app.services.market_events.repository import MarketEventsRepository

logger = logging.getLogger(__name__)

SOURCE = "tradingview_calendar"
CATEGORY = "economic"
DEFAULT_COUNTRIES: tuple[str, ...] = ("KR", "US", "CN", "JP", "EU")
KST = timezone(timedelta(hours=9), name="KST")

#: Country -> market. KR and US have their own markets; the rest are "global",
#: the market the other macro sources already use. Sending a country to a
#: market the taxonomy does not know would fail validation, so this stays closed.
COUNTRY_MARKETS: Mapping[str, str] = {"KR": "kr", "US": "us"}

#: Importance tag stored in the integer ``importance`` column. ``3`` is the
#: value the /invest calendar reads as high impact.
IMPORTANCE_RANK: Mapping[str, int] = {"low": 1, "medium": 2, "high": 3}

VALUE_FIELDS: tuple[str, ...] = ("actual", "forecast", "previous")

#: Closed reasons recorded in ``value_details.missing`` for an absent value.
REASON_NOT_RELEASED = "not_released"  # actual before the release instant
REASON_NOT_PROVIDED = "not_provided"  # the provider sent no value

#: Closed skip reasons for rows that cannot be written.
SKIP_NO_PROVIDER_ID = "no_provider_id"
SKIP_NO_TITLE = "no_title"
SKIP_NO_COUNTRY = "no_country"
SKIP_NO_RELEASE_TIME = "no_release_time"
SKIP_COUNTRY_NOT_REQUESTED = "country_not_requested"
SKIP_OUTSIDE_WINDOW = "outside_window"

MAX_WINDOW_DAYS = 31


def market_for_country(country: str) -> str:
    return COUNTRY_MARKETS.get(country.upper(), "global")


class EconomicRowSkipped(ValueError):
    """A provider row that cannot be stored. Carries a closed ``reason``."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class EconomicEventRecord:
    """One normalized provider row, ready for the revision-aware writer."""

    source_event_id: str
    market: str
    partition_date: date
    period: str | None
    unit: str | None
    event: dict[str, Any]
    value_base: dict[str, Any]
    values: dict[str, Decimal | None]
    content: dict[str, Any]
    content_hash: str


def _to_utc_instant(value: Any) -> datetime | None:
    """A UTC-aware instant from a library value, or None.

    ``NaT`` and NaN compare unequal to themselves; naive datetimes are not
    trusted, since the library always returns UTC.
    """
    if value is None:
        return None
    if value != value:  # NaT / NaN
        return None
    if hasattr(value, "to_pydatetime"):
        value = value.to_pydatetime()
    if not isinstance(value, datetime) or value.tzinfo is None:
        return None
    return value.astimezone(UTC)


def _decimal_value(value: Any) -> Decimal | None:
    """An exact decimal, or None for absent / non-finite / unparseable values."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        result = value
    elif isinstance(value, float):
        # float() first: a numpy float64 repr is "np.float64(...)", not a number.
        plain = float(value)
        if not math.isfinite(plain):
            return None
        result = Decimal(repr(plain))
    elif isinstance(value, int):
        result = Decimal(value)
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            result = Decimal(text)
        except InvalidOperation:
            return None
    else:
        return None
    return result if result.is_finite() else None


def _raw_text(value: Any) -> str | None:
    """The provider value as text for ``value_details.raw``, without rounding."""
    if value is None or value != value:
        return None
    if isinstance(value, float):
        return repr(float(value))
    text = str(value).strip()
    return text or None


def _text_or_none(value: Any) -> str | None:
    if value is None or value != value:
        return None
    text = str(value).strip()
    return text or None


def content_hash(content: Mapping[str, Any]) -> str:
    """sha256 of the canonical JSON of the value-bearing content."""
    canonical = json.dumps(
        content, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def normalize_economic_row(
    row: Mapping[str, Any], *, observed_at: datetime
) -> EconomicEventRecord:
    """Normalize one tvscreener economic-calendar row. Pure: no I/O.

    ``observed_at`` is our clock at the fetch. It decides whether an empty
    ``actual`` means "not released yet" or "provider sent none".
    """
    provider_id = _text_or_none(row.get("id"))
    if provider_id is None:
        raise EconomicRowSkipped(SKIP_NO_PROVIDER_ID)
    title = _text_or_none(row.get("title"))
    if title is None:
        raise EconomicRowSkipped(SKIP_NO_TITLE)
    country = _text_or_none(row.get("country"))
    if country is None:
        raise EconomicRowSkipped(SKIP_NO_COUNTRY)
    country = country.upper()
    release = _to_utc_instant(row.get("date"))
    if release is None:
        raise EconomicRowSkipped(SKIP_NO_RELEASE_TIME)
    reference = _to_utc_instant(row.get("reference_date"))

    importance_name = _text_or_none(row.get("importance"))
    importance = IMPORTANCE_RANK.get(importance_name or "")

    currency = _text_or_none(row.get("currency"))
    indicator = _text_or_none(row.get("indicator"))
    period = _text_or_none(row.get("period"))
    unit = _text_or_none(row.get("unit"))
    scale = _text_or_none(row.get("scale"))

    values: dict[str, Decimal | None] = {}
    raw: dict[str, str | None] = {}
    for name in VALUE_FIELDS:
        values[name] = _decimal_value(row.get(name))
        raw[name] = _raw_text(row.get(name))

    missing: dict[str, str] = {}
    for name in VALUE_FIELDS:
        if values[name] is None:
            if name == "actual" and release > observed_at:
                missing[name] = REASON_NOT_RELEASED
            else:
                missing[name] = REASON_NOT_PROVIDED

    release_iso = release.isoformat()
    reference_iso = reference.isoformat() if reference is not None else None
    content = {
        "title": title,
        "country": country,
        "currency": currency,
        "indicator": indicator,
        "period": period,
        "unit": unit,
        "scale": scale,
        "importance": importance_name,
        "release_time_utc": release_iso,
        "reference_date": reference_iso,
        "actual": _decimal_text(values["actual"]),
        "forecast": _decimal_text(values["forecast"]),
        "previous": _decimal_text(values["previous"]),
    }

    market = market_for_country(country)
    local_date = release.astimezone(KST).date()
    seconds_exact = release.second == 0 and release.microsecond == 0
    event = {
        "category": CATEGORY,
        "market": market,
        "country": country,
        "currency": currency,
        "symbol": None,
        "company_name": None,
        "title": title,
        "event_date": local_date,
        "release_time_utc": release,
        "release_time_local": None,
        "source_timezone": "UTC",
        "time_hint": "unknown",
        "importance": importance,
        "status": "released" if values["actual"] is not None else "scheduled",
        "source": SOURCE,
        "source_event_id": provider_id,
        "source_url": None,
        "fiscal_year": None,
        "fiscal_quarter": None,
        "published_at": release,
        "published_offset": "+00:00",
        "published_date": None,
        "published_precision": "minute" if seconds_exact else "second",
        "first_received_at": observed_at,
        "fetched_at": observed_at,
        "raw_payload_json": {
            "provider": "tvscreener.get_economic_calendar",
            "id": provider_id,
            "title": title,
            "indicator": indicator,
            "period": period,
            "unit": unit,
            "scale": scale,
            "importance": importance_name,
            "source": _text_or_none(row.get("source")),
            "category": _text_or_none(row.get("category")),
            "ticker": _text_or_none(row.get("ticker")),
            "release_time_raw": release_iso,
            "reference_date_raw": reference_iso,
        },
    }
    value_base = {
        "missing": missing,
        "raw": raw,
        "scale": scale,
        "reference_date": reference_iso,
    }
    return EconomicEventRecord(
        source_event_id=provider_id,
        market=market,
        partition_date=local_date,
        period=period,
        unit=unit,
        event=event,
        value_base=value_base,
        values=values,
        content=content,
        content_hash=content_hash(content),
    )


def _decimal_text(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


def build_value_payload(
    record: EconomicEventRecord,
    *,
    observed_at: datetime,
    prior_first_observed: Mapping[str, str],
) -> dict[str, Any]:
    """The one value row for an event, with first-observed times carried forward."""
    first: dict[str, str] = {}
    for name in VALUE_FIELDS:
        if record.values[name] is None:
            continue
        first[name] = prior_first_observed.get(name) or observed_at.isoformat()
    details = {
        **record.value_base,
        "first_observed_at": first,
    }
    return {
        "metric_name": "actual",
        "period": record.period,
        "actual": record.values["actual"],
        "forecast": record.values["forecast"],
        "previous": record.values["previous"],
        "unit": record.unit,
        "value_details": details,
    }


# -- fetch seam --------------------------------------------------------------

FetchRows = Callable[[date, date, Sequence[str]], Awaitable[list[dict[str, Any]]]]


def frame_to_rows(frame: Any) -> list[dict[str, Any]]:
    """Turn the library's DataFrame into plain row mappings."""
    return [dict(record) for record in frame.to_dict(orient="records")]


async def fetch_economic_calendar_rows(
    from_kst: date, to_kst: date, countries: Sequence[str]
) -> list[dict[str, Any]]:
    """Fetch one KST window via ``tvscreener.get_economic_calendar``.

    The library takes UTC days, so the request starts one UTC day earlier: a
    KST day begins at 15:00 UTC on the day before. Rows are filtered to the
    KST window afterwards.
    """
    import tvscreener

    frame = await asyncio.to_thread(
        tvscreener.get_economic_calendar,
        from_kst - timedelta(days=1),
        to_kst,
        countries=list(countries),
        importance=None,
    )
    return frame_to_rows(frame)


# -- collection --------------------------------------------------------------


@dataclass
class CollectionReport:
    from_date: date
    to_date: date
    countries: tuple[str, ...]
    fetched: int = 0
    in_window: int = 0
    skipped: Counter[str] = field(default_factory=Counter)
    fetch_error: str | None = None
    observed_at: datetime | None = None
    records: list[EconomicEventRecord] = field(default_factory=list)
    partitions: list[tuple[str, date]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "window_kst": {
                "from": self.from_date.isoformat(),
                "to": self.to_date.isoformat(),
            },
            "countries": list(self.countries),
            "fetched": self.fetched,
            "in_window": self.in_window,
            "skipped": dict(sorted(self.skipped.items())),
            "fetch_error": self.fetch_error,
            "partitions": [
                {"market": market, "date": day.isoformat()}
                for market, day in self.partitions
            ],
        }


def validate_window(from_date: date, to_date: date) -> None:
    if to_date < from_date:
        raise ValueError("to-date is before from-date")
    if (to_date - from_date).days + 1 > MAX_WINDOW_DAYS:
        raise ValueError(f"window longer than {MAX_WINDOW_DAYS} days")


def default_window() -> tuple[date, date]:
    today = today_kst()
    return today - timedelta(days=1), today + timedelta(days=7)


async def collect_economic_calendar(
    from_date: date,
    to_date: date,
    countries: Sequence[str] = DEFAULT_COUNTRIES,
    *,
    observed_at: datetime | None = None,
    fetch_rows: FetchRows | None = None,
) -> CollectionReport:
    """Fetch and normalize one KST window. Never writes."""
    validate_window(from_date, to_date)
    normalized_countries = tuple(dict.fromkeys(c.upper() for c in countries))
    if not normalized_countries:
        raise ValueError("at least one country is required")
    observed = observed_at or datetime.now(UTC)
    report = CollectionReport(
        from_date=from_date,
        to_date=to_date,
        countries=normalized_countries,
        observed_at=observed,
    )
    days = [
        from_date + timedelta(days=offset)
        for offset in range((to_date - from_date).days + 1)
    ]
    markets = sorted({market_for_country(c) for c in normalized_countries})
    report.partitions = [(market, day) for market in markets for day in days]

    fetch = fetch_rows or fetch_economic_calendar_rows
    try:
        rows = await fetch(from_date, to_date, normalized_countries)
    except Exception as exc:  # network / HTTP / library error: one closed name
        report.fetch_error = type(exc).__name__
        logger.warning("economic calendar fetch failed: %s", report.fetch_error)
        return report

    report.fetched = len(rows)
    for row in rows:
        try:
            record = normalize_economic_row(row, observed_at=observed)
        except EconomicRowSkipped as exc:
            report.skipped[exc.reason] += 1
            continue
        if record.event["country"] not in normalized_countries:
            report.skipped[SKIP_COUNTRY_NOT_REQUESTED] += 1
            continue
        if not from_date <= record.partition_date <= to_date:
            report.skipped[SKIP_OUTSIDE_WINDOW] += 1
            continue
        report.records.append(record)
    report.in_window = len(report.records)
    return report


# -- writing -----------------------------------------------------------------


async def _write_record(
    repo: MarketEventsRepository,
    record: EconomicEventRecord,
    *,
    observed_at: datetime,
) -> str:
    """Write one provider row. Returns ``inserted``, ``revised`` or ``unchanged``."""
    sid = record.source_event_id
    await repo.lock_revision_identity(
        source=SOURCE, category=CATEGORY, market=record.market, source_event_id=sid
    )
    latest = await repo.latest_revision(
        source=SOURCE, category=CATEGORY, market=record.market, source_event_id=sid
    )
    if latest is not None and latest.content_hash == record.content_hash:
        return "unchanged"
    appended = await repo.append_revision(
        source=SOURCE,
        category=CATEGORY,
        market=record.market,
        source_event_id=sid,
        content_hash=record.content_hash,
        observed_at=observed_at,
        provider_updated_at=None,
        raw_payload_json=record.content,
    )
    if not appended:
        # A concurrent writer took this sequence number. Updating the current
        # row anyway would leave the revision log disagreeing with it.
        raise RuntimeError(f"economic calendar revision for {sid} was not recorded")

    prior: dict[str, str] = {}
    existing = await repo.get_provider_event(
        source=SOURCE, category=CATEGORY, market=record.market, source_event_id=sid
    )
    if existing is not None:
        stored = await repo.get_value(
            existing.id, metric_name="actual", period=record.period
        )
        if stored is not None and isinstance(stored.value_details, dict):
            prior = dict(stored.value_details.get("first_observed_at") or {})
    value = build_value_payload(
        record, observed_at=observed_at, prior_first_observed=prior
    )
    await repo.upsert_event_with_values(record.event, [value], replace_values=True)
    return "inserted" if latest is None else "revised"


@dataclass
class WriteReport:
    written: Counter[str] = field(default_factory=Counter)
    partitions: list[dict[str, Any]] = field(default_factory=list)

    @property
    def failed_partitions(self) -> int:
        return sum(1 for p in self.partitions if p["status"] == "failed")

    def to_dict(self) -> dict[str, Any]:
        return {
            "written": dict(sorted(self.written.items())),
            "partitions": self.partitions,
        }


async def _mark_partition(
    db: Any,
    repo: MarketEventsRepository,
    *,
    market: str,
    day: date,
    failure: str | None,
    event_count: int,
) -> None:
    partition: MarketEventIngestionPartition = await repo.get_or_create_partition(
        source=SOURCE, category=CATEGORY, market=market, partition_date=day
    )
    if failure is None:
        await repo.mark_partition_succeeded(partition, event_count=event_count)
    else:
        await repo.mark_partition_failed(partition, error=failure)
    await db.commit()


async def write_economic_calendar(
    db: Any,
    report: CollectionReport,
    *,
    observed_at: datetime | None = None,
) -> WriteReport:
    """Write a collected window. One transaction per partition.

    A fetch error marks every partition of the window failed, so a later run
    re-reads the whole window. A write error rolls back only its partition.
    """
    observed = observed_at or report.observed_at or datetime.now(UTC)
    out = WriteReport()
    repo = MarketEventsRepository(db)

    if report.fetch_error is not None:
        failure = f"economic_calendar_fetch_failed:{report.fetch_error}"
        for market, day in report.partitions:
            await _mark_partition(
                db, repo, market=market, day=day, failure=failure, event_count=0
            )
            out.partitions.append(
                {"market": market, "date": day.isoformat(), "status": "failed"}
            )
        return out

    by_partition: dict[tuple[str, date], list[EconomicEventRecord]] = {}
    for record in report.records:
        by_partition.setdefault((record.market, record.partition_date), []).append(
            record
        )

    for market, day in report.partitions:
        records = by_partition.get((market, day), [])
        counts: Counter[str] = Counter()
        try:
            for record in records:
                counts[await _write_record(repo, record, observed_at=observed)]
            await _mark_partition(
                db,
                repo,
                market=market,
                day=day,
                failure=None,
                event_count=len(records),
            )
            status = "succeeded"
            out.written.update(counts)
        except Exception as exc:
            await db.rollback()
            failure = f"economic_calendar_write_failed:{type(exc).__name__}"
            logger.exception("economic calendar write failed for %s %s", market, day)
            await _mark_partition(
                db, repo, market=market, day=day, failure=failure, event_count=0
            )
            status = "failed"
        out.partitions.append(
            {
                "market": market,
                "date": day.isoformat(),
                "status": status,
                "event_count": len(records),
            }
        )
    return out


__all__ = [
    "CATEGORY",
    "DEFAULT_COUNTRIES",
    "SOURCE",
    "CollectionReport",
    "EconomicEventRecord",
    "EconomicRowSkipped",
    "WriteReport",
    "build_value_payload",
    "collect_economic_calendar",
    "content_hash",
    "default_window",
    "fetch_economic_calendar_rows",
    "frame_to_rows",
    "market_for_country",
    "normalize_economic_row",
    "validate_window",
    "write_economic_calendar",
]
