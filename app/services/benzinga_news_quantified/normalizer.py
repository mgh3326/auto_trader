"""Pure normalizer from one NewsQuantified record to market_events (hk 7188).

No database access and no clock read: the caller passes ``first_received_at``
(our clock, written on insert only) and ``fetched_at``.

**Category** ``news_reaction`` names what a row holds — one news item and the
price reaction measured around it — without the provider product name (the
``source`` column already says ``benzinga``), and keeps it apart from
``breaking_news`` (headline capture, hk 6579) and ``wiim`` (a written cause).

**Time.** The official docs state no timezone for ``PUBt`` / ``RECt``
(checked 2026-11-29; only ``updated_since`` is documented as UTC) and their
200 example writes both as ``YYYY-MM-DD HH:MM:SS.fff`` without an offset. They
are read as UTC **by observation, not by documentation** (design decision on
hk 7188, 2026-11-29: in 1000 sampled rows of 11-06..11-27 every
``NewsSess=Main`` row fell inside 14:30-21:00 UTC and ``PUBt == RECt``). Every
page is re-checked: each ``Main`` row, read as UTC, must fall inside the
standard 09:30-16:00 America/New_York band of its date. The band is **not** cut
short on an early-close day: the provider keeps labelling ``Main`` up to 16:00
ET there (measured on 11-27). A full holiday or weekend has no ``Main`` rows to
expect. If any ``Main`` row fails, the page's offset-less instants stay null with
``timezone_check_failed``. Raw strings are always kept. A value that carries its
own offset is converted as stated and needs no check.

``event_date`` is the US/Eastern date of the publish instant. Without an
instant it is the calendar date the provider wrote in ``PUBt``, else the
provider's ``Date`` field; ``_auto_trader.event_date_basis`` records which.

**Observation time.** Reactions fill in after publication, so every stored
value carries ``value_details.first_observed_at``: when this exact value was
first seen (:func:`with_observed_times`). A value that arrives or changes later
gets the later read's time, never the article's ``first_received_at``.

**Numbers** are exact: the provider's decimal string is stored in
``value_details.actual`` (the shared ``Numeric(28, 8)`` column rounds), and a
value that cannot be read is null with a closed reason, never 0.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from app.core.symbol import to_db_symbol
from app.services.benzinga_calendars.normalizers import (
    MARKET,
    MAX_RAW_STRING,
    SOURCE,
    bounded_payload,
    content_hash,
)
from app.services.market_events.session_calendar import (
    SessionStatus,
    trading_session_status,
)

CATEGORY = "news_reaction"
#: Namespace for our own annotations inside the provider payload.
ANNOTATION_KEY = "_auto_trader"
#: Annotation holding ``{metric_name: first observation of its current value}``.
OBSERVED_MAP_KEY = "value_first_observed_at"

# Closed reasons for an instant that stays null.
TIME_MISSING = "missing"
TIME_UNPARSABLE = "unparsable"
TIME_ZONE_CHECK_FAILED = "timezone_check_failed"

# What an instant's zone rests on.
ZONE_BASIS_OBSERVED = "UTC by observation (NewsSess vs XNYS session), not documented"
ZONE_BASIS_STATED = "offset stated in the value"

#: ``NewsSess`` value of a regular-session item (compared case-insensitively).
MAIN_SESSION = "main"
#: The Eastern wall-clock band of ``Main`` items, early-close days included.
MAIN_BAND_OPEN = time(9, 30)
MAIN_BAND_CLOSE = time(16, 0)

# Closed ``event_date_basis`` values.
BASIS_EASTERN_INSTANT = "eastern_publish_instant"
BASIS_PUBLISH_RAW_DATE = "publish_raw_date"
BASIS_PROVIDER_DATE = "provider_date_field"

# Closed reasons for a null value.
VALUE_ABSENT = "field_absent"
VALUE_EMPTY = "empty"
VALUE_NOT_NUMERIC = "not_numeric"
VALUE_OUT_OF_RANGE = "out_of_range"

# Closed reasons for a rejected record.
REJECT_ARTICLE_ID = "article_id_missing"
REJECT_SYMBOL_MISSING = "symbol_missing"
REJECT_SYMBOL_INVALID = "symbol_invalid"
REJECT_DATE = "date_missing"

#: ``(metric_name, provider field, unit)``.
METRICS: tuple[tuple[str, str, str], ...] = (
    ("reaction_30s", "30_Seconds%", "%"),
    ("reaction_1m", "1_Minute%", "%"),
    ("reaction_5m", "5_Minutes%", "%"),
    ("reaction_10m", "10_Minutes%", "%"),
    ("reaction_30m", "30_Minutes%", "%"),
    ("reaction_60m", "60_Minutes%", "%"),
    ("reaction_90m", "90_Minutes%", "%"),
    ("reaction_120m", "120_Minutes%", "%"),
    ("pre_vwap", "PreVWAP", "USD/share"),
    ("post_vwap", "PostVWAP", "USD/share"),
    ("main_vwap", "MainVWAP", "USD/share"),
    ("all_vwap", "AllVWAP", "USD/share"),
    ("eod_vwap", "EODVWAP", "USD/share"),
    ("prev_close", "PrevClose", "USD/share"),
    ("day_open", "DayOpen", "USD/share"),
    ("eod_close", "EODClose", "USD/share"),
    ("spy_close", "SPYclose", "USD/share"),
    ("volume_ratio", "Vol_Ratio", "ratio"),
)

_EASTERN = ZoneInfo("America/New_York")
# The DB symbol shape for US tickers (dot class separator).
_US_SYMBOL_RE = re.compile(r"[A-Z][A-Z0-9]{0,9}(?:\.[A-Z0-9]{1,4})?")
_DATE_PREFIX_RE = re.compile(r"([0-9]{4}-[0-9]{2}-[0-9]{2})(?:[T ]|\Z)")
_SLASH_DATE_RE = re.compile(r"([0-9]{1,2})/([0-9]{1,2})/([0-9]{4})")
_MAX_ARTICLE_ID = 128


class RowRejected(ValueError):
    """A record that cannot be stored; ``reason`` is a closed code."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class NormalizedNews:
    event: dict[str, Any]
    values: list[dict[str, Any]]
    #: Revision hash of what is stored; differs for a failed timezone check.
    content_hash: str
    #: Revision hash of the same provider record read with a trusted timezone.
    #: A stored trusted version is never downgraded by an untrusted re-read.
    record_hash: str
    zone_trusted: bool
    #: The provider's record creation stamp, used only to order duplicates.
    created: int


@dataclass(frozen=True)
class ProviderInstant:
    raw: str | None
    utc: datetime | None
    reason: str | None
    basis: str | None = None

    def annotation(self) -> dict[str, str | None]:
        return {
            "raw": self.raw,
            "utc": self.utc.isoformat() if self.utc else None,
            "reason": self.reason,
            "basis": self.basis,
        }


@dataclass
class TimezoneCheck:
    """``Main`` rows of one page against the standard regular-session band.

    ``main_rows`` and ``outside_session`` are keyed by the Eastern offset of the
    row's day (``EST`` / ``EDT``).
    """

    main_rows: dict[str, int] = field(default_factory=dict)
    outside_session: dict[str, int] = field(default_factory=dict)
    first_outside: str | None = None

    @property
    def trusted(self) -> bool:
        return not self.outside_session


def _text(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return value.strip() or None


def parse_provider_instant(value: Any, *, zone_trusted: bool) -> ProviderInstant:
    """Keep the raw string; read an offset-less value as UTC only when trusted."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return ProviderInstant(None, None, TIME_MISSING)
    if not isinstance(value, str):
        return ProviderInstant(None, None, TIME_UNPARSABLE)
    raw = value[:MAX_RAW_STRING]
    text = value.strip()
    # A bare date is no instant; ``fromisoformat`` would make it midnight.
    if len(text) <= 10:
        return ProviderInstant(raw, None, TIME_UNPARSABLE)
    try:
        parsed = datetime.fromisoformat(text)
        if parsed.utcoffset() is not None:
            return ProviderInstant(raw, parsed.astimezone(UTC), None, ZONE_BASIS_STATED)
    except (ValueError, OverflowError):
        return ProviderInstant(raw, None, TIME_UNPARSABLE)
    if not zone_trusted:
        return ProviderInstant(raw, None, TIME_ZONE_CHECK_FAILED)
    return ProviderInstant(raw, parsed.replace(tzinfo=UTC), None, ZONE_BASIS_OBSERVED)


def _main_band(day: date) -> tuple[datetime, datetime]:
    """UTC bounds of the standard band on one Eastern date (DST-aware)."""
    return (
        datetime.combine(day, MAIN_BAND_OPEN, tzinfo=_EASTERN).astimezone(UTC),
        datetime.combine(day, MAIN_BAND_CLOSE, tzinfo=_EASTERN).astimezone(UTC),
    )


def check_page_timezone(
    rows: Sequence[Mapping[str, Any]],
    *,
    session_status: Callable[..., SessionStatus] = trading_session_status,
) -> TimezoneCheck:
    """Test the UTC reading of one page against its ``Main`` rows (pure).

    Only rows that rest on that reading count: a US ticker, ``NewsSess=Main``
    and an offset-less ``PUBt``. Each must fall inside 09:30-16:00 ET of its
    date, bounds included, whether or not the exchange closes early that day. A
    ``Main`` row on a full holiday or weekend, or on a date the calendar cannot
    classify, counts as outside. Rows of other sessions are never judged.
    """
    check = TimezoneCheck()
    status_by_day: dict[date, SessionStatus] = {}
    for row in rows:
        session = _text(row.get("NewsSess"))
        if session is None or session.casefold() != MAIN_SESSION:
            continue
        try:
            if _symbol(row) is None:
                continue
        except RowRejected:
            continue
        publish = parse_provider_instant(row.get("PUBt"), zone_trusted=True)
        if publish.utc is None or publish.basis != ZONE_BASIS_OBSERVED:
            continue
        eastern = publish.utc.astimezone(_EASTERN)
        regime = "EDT" if eastern.dst() else "EST"
        day = eastern.date()
        if day not in status_by_day:
            status_by_day[day] = session_status("us", day)
        opens, closes = _main_band(day)
        check.main_rows[regime] = check.main_rows.get(regime, 0) + 1
        if status_by_day[day] != "open" or not opens <= publish.utc <= closes:
            check.outside_session[regime] = check.outside_session.get(regime, 0) + 1
            check.first_outside = check.first_outside or publish.raw
    return check


def _written_date(value: Any) -> date | None:
    """``YYYY-MM-DD[...]`` or ``M/D/YYYY`` exactly as the provider wrote it."""
    raw = _text(value)
    if raw is None:
        return None
    try:
        if match := _DATE_PREFIX_RE.match(raw):
            return date.fromisoformat(match.group(1))
        if match := _SLASH_DATE_RE.fullmatch(raw):
            month, day, year = (int(part) for part in match.groups())
            return date(year, month, day)
    except ValueError:
        return None
    return None


def resolve_event_date(
    publish: ProviderInstant, provider_date: Any
) -> tuple[date, str] | None:
    """The row's date and which evidence it came from; ``None`` when unknown."""
    if publish.utc is not None:
        return publish.utc.astimezone(_EASTERN).date(), BASIS_EASTERN_INSTANT
    if (written := _written_date(publish.raw)) is not None:
        return written, BASIS_PUBLISH_RAW_DATE
    if (written := _written_date(provider_date)) is not None:
        return written, BASIS_PROVIDER_DATE
    return None


def exact_value(row: Mapping[str, Any], key: str) -> tuple[Decimal | None, str | None]:
    """``(number, None)`` or ``(None, closed reason)`` for one provider field."""
    if key not in row:
        return None, VALUE_ABSENT
    value = row[key]
    if value is None or (isinstance(value, str) and not value.strip()):
        return None, VALUE_EMPTY
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        return None, VALUE_NOT_NUMERIC
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None, VALUE_NOT_NUMERIC
    if not number.is_finite():
        return None, VALUE_NOT_NUMERIC
    exponent = number.as_tuple().exponent
    # Numeric(28, 8) holds 20 integer digits; the exact string stays bounded.
    if (
        len(number.as_tuple().digits) > 40
        or not -28 <= exponent <= 20
        or number.adjusted() >= 20
    ):
        return None, VALUE_OUT_OF_RANGE
    return number, None


def _values(row: Mapping[str, Any]) -> list[dict[str, Any]]:
    values: list[dict[str, Any]] = []
    for metric, key, unit in METRICS:
        number, reason = exact_value(row, key)
        details: dict[str, str | None] = {
            "actual": None if number is None else format(number, "f")
        }
        if reason is not None:
            details["reason"] = reason
        values.append(
            {
                "metric_name": metric,
                "period": None,
                "actual": number,
                "unit": unit,
                "value_details": details,
            }
        )
    return values


def _article_id(row: Mapping[str, Any]) -> str | None:
    """``ResourceID`` (the article), else ``_id`` (the record)."""
    for key in ("ResourceID", "_id"):
        value = row.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            value = str(value)
        if (text := _text(value)) is not None and len(text) <= _MAX_ARTICLE_ID:
            return text
    return None


def _symbol(row: Mapping[str, Any]) -> str | None:
    """The US DB symbol, or ``None`` for a ticker of another market."""
    raw = _text(row.get("Symb"))
    if raw is None:
        raise RowRejected(REJECT_SYMBOL_MISSING)
    # Exchange-prefixed (``TSX:RY``) and cash-tag (``$BTC``) tickers are not US.
    if ":" in raw or raw.startswith("$"):
        return None
    symbol = to_db_symbol(raw).upper()
    if _US_SYMBOL_RE.fullmatch(symbol) is None:
        raise RowRejected(REJECT_SYMBOL_INVALID)
    return symbol


def with_observed_times(
    item: NormalizedNews,
    *,
    previous_payload: Mapping[str, Any] | None,
    observed_at: datetime,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """``(event, values)`` stamped with when each present value was first seen.

    ``previous_payload`` is the newest stored version of the record. A value it
    already held, unchanged, keeps its time; a value that is new or different is
    dated ``observed_at``. A null value has no time. The times also go into the
    event payload, so every revision keeps the ones it was written with (pure).
    """
    previous = previous_payload or {}
    earlier = (previous.get(ANNOTATION_KEY) or {}).get(OBSERVED_MAP_KEY) or {}
    stamps: dict[str, str] = {}
    values: list[dict[str, Any]] = []
    for (metric, key, _unit), value in zip(METRICS, item.values, strict=True):
        current = value["value_details"]["actual"]
        if current is None:
            values.append(value)
            continue
        before, _reason = exact_value(previous, key)
        unchanged = before is not None and format(before, "f") == current
        stamp = (earlier.get(metric) if unchanged else None) or (
            observed_at.astimezone(UTC).isoformat()
        )
        stamps[metric] = stamp
        details = {**value["value_details"], "first_observed_at": stamp}
        values.append({**value, "value_details": details})
    payload = dict(item.event["raw_payload_json"])
    payload[ANNOTATION_KEY] = {**payload[ANNOTATION_KEY], OBSERVED_MAP_KEY: stamps}
    return {**item.event, "raw_payload_json": payload}, values


def normalize_news_row(
    row: dict[str, Any],
    *,
    first_received_at: datetime,
    fetched_at: datetime,
    zone_trusted: bool,
) -> NormalizedNews | None:
    """Normalize one record.

    Returns ``None`` for a non-US ticker (out of scope). Raises
    :class:`RowRejected` for a record that cannot be identified or dated.
    """
    symbol = _symbol(row)
    if symbol is None:
        return None
    article_id = _article_id(row)
    if article_id is None:
        raise RowRejected(REJECT_ARTICLE_ID)
    publish = parse_provider_instant(row.get("PUBt"), zone_trusted=zone_trusted)
    receive = parse_provider_instant(row.get("RECt"), zone_trusted=zone_trusted)
    dated = resolve_event_date(publish, row.get("Date"))
    if dated is None:
        raise RowRejected(REJECT_DATE)
    event_date, basis = dated

    payload = bounded_payload(row)
    payload[ANNOTATION_KEY] = {
        "event_date_basis": basis,
        "timezone_check": "passed" if zone_trusted else "failed",
        "publish_time": publish.annotation(),
        "receive_time": receive.annotation(),
    }
    headline = _text(row.get("Headlines"))
    event = {
        "category": CATEGORY,
        "market": MARKET,
        "country": "US",
        "currency": "USD",
        "symbol": symbol,
        "company_name": None,
        "title": headline[:MAX_RAW_STRING] if headline else f"{symbol} news reaction",
        "event_date": event_date,
        "release_time_utc": None,
        "release_time_local": None,
        "source_timezone": None,
        "time_hint": "unknown",
        "importance": None,
        "status": "released",
        "source": SOURCE,
        "source_event_id": f"{SOURCE}:{CATEGORY}:{article_id}:{symbol}",
        "source_url": None,
        "fiscal_year": None,
        "fiscal_quarter": None,
        "raw_payload_json": payload,
        "fetched_at": fetched_at,
        "first_received_at": first_received_at,
        "provider_created_at": publish.utc,
        "provider_created_raw": publish.raw,
        "provider_updated_at": None,
        "provider_updated_raw": None,
    }
    created = row.get("created")
    record_hash = content_hash(row)
    return NormalizedNews(
        event=event,
        values=_values(row),
        content_hash=(
            record_hash
            if zone_trusted
            else content_hash({"row": row, "timezone_check": "failed"})
        ),
        record_hash=record_hash,
        zone_trusted=zone_trusted,
        created=created if type(created) is int else 0,
    )


__all__ = [
    "ANNOTATION_KEY",
    "BASIS_EASTERN_INSTANT",
    "BASIS_PROVIDER_DATE",
    "BASIS_PUBLISH_RAW_DATE",
    "CATEGORY",
    "MARKET",
    "METRICS",
    "OBSERVED_MAP_KEY",
    "SOURCE",
    "TIME_ZONE_CHECK_FAILED",
    "ZONE_BASIS_OBSERVED",
    "ZONE_BASIS_STATED",
    "NormalizedNews",
    "ProviderInstant",
    "RowRejected",
    "TimezoneCheck",
    "check_page_timezone",
    "exact_value",
    "normalize_news_row",
    "parse_provider_instant",
    "resolve_event_date",
    "with_observed_times",
]
