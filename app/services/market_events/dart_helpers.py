"""Market-wide DART daily filing list on the official OpenDART API (hk 6408).

``fetch_dart_filings_for_date`` reads ``list.json`` (공시검색) for one receipt
day, page by page, through the same closed-error client that the capital detail
path uses (``dart_capital``). The official list is the source of rows and of the
receipt-number identity. Its ``rcept_dt`` is a date only (``YYYYMMDD``).

The receipt time (HH:MM) still comes from the same day's public ``search.ax``
scrape, used as an enrichment only: ``fetch_dart_receipt_times_for_date``
returns the scraped times by exact ``rcept_no``, and ``join_receipt_times``
applies them to official rows. A failed scrape or a missing match leaves the
official row date-only (fail-open). The scrape is read by our own paged
reader (hk 7434); the key-less ``dsab007/detailSearch.ax`` list was checked
and carries no time column, so it is not a receipt-time source.

The corp-code registry (``corpCode.xml``) is still used, but only for rows whose
list entry has no ``stock_code`` (unlisted issuers).
"""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
import re
import tempfile
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from app.core.config import settings
from app.services.market_events.dart_symbol_resolution import normalize_dart_corp_name

logger = logging.getLogger(__name__)

DART_CORP_REGISTRY_TTL_SECONDS = 7 * 24 * 60 * 60
DART_CORP_REGISTRY_CACHE_PATH = Path(
    "/tmp/auto_trader/opendartreader/dart_corp_registry.json"
)
DART_CORP_REGISTRY_LOCK_PATH = DART_CORP_REGISTRY_CACHE_PATH.with_suffix(".lock")

# The public 기간별 공시 list is the only key-less page that carries the HH:MM
# receipt column. ``dsab007/detailSearch.ax`` (the other key-less list the
# operator's extraction project uses) was checked on 2026-11-30: its result
# table has 접수일자 only, so it cannot replace this source (hk 7434).
DART_RECEIPT_SEARCH_URL = "https://dart.fss.or.kr/dsac001/search.ax"
DART_SCRAPE_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/105.0.3904.108 Safari/537.36"
)
DART_SCRAPE_TIMEOUT_SECONDS = 15.0
DART_SCRAPE_PAGE_SLEEP_SECONDS = 0.5
# A page that comes back empty or unreadable before the declared row count is
# reached is retried this many times before the whole read fails. DART is
# known to throttle rapid sequential calls (runbook §pacing), so a transient
# fragment must never be read as the end of the list.
DART_SCRAPE_PAGE_ATTEMPTS = 3

_DART_EMPTY_PAGE = "검색된 자료가 없습니다"
_RECEIPT_LINK_RE = re.compile(r"rcpNo=([0-9]{8,})")
_HHMM_RE = re.compile(r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
_TOTAL_COUNT_RE = re.compile(r"[0-9][0-9,]*")
# A scraped receipt value that carries a time of day: a date, then HH:MM.
_TIMED_RECEIPT_RE = re.compile(
    r"^([0-9]{4}-[0-9]{2}-[0-9]{2})[T ][0-9]{2}:[0-9]{2}(?::[0-9]{2})?$"
)

# OpenDART list.json page size (max 100) and the most pages one receipt day may
# take before the list is refused as incomplete. 50 pages is 5,000 filings.
DART_LIST_PAGE_COUNT = 100
DART_LIST_MAX_PAGES = 50


def dart_row_stock_code(row: dict[str, Any]) -> str:
    """Return the normalized explicit stock code, if the scraped row has one."""
    return (row.get("stock_code") or row.get("corp_cls_stock_code") or "").strip()


@contextmanager
def _corp_registry_lock():
    DART_CORP_REGISTRY_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(DART_CORP_REGISTRY_LOCK_PATH, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _registry_from_frame(frame: Any) -> dict[str, list[dict[str, str]]]:
    required = {"corp_code", "corp_name", "stock_code", "modify_date"}
    columns = getattr(frame, "columns", None)
    if columns is None or not required.issubset(columns):
        raise ValueError("DART corp registry response has an invalid schema")

    registry: dict[str, list[dict[str, str]]] = defaultdict(list)
    for row in frame.to_dict(orient="records"):
        name = normalize_dart_corp_name(row.get("corp_name"))
        if not name:
            continue
        corp_code = str(row.get("corp_code") or "").strip()
        stock_code = str(row.get("stock_code") or "").strip()
        modify_date = str(row.get("modify_date") or "").strip()
        registry[name].append(
            {
                "corp_code": corp_code,
                "stock_code": stock_code,
                "modify_date": modify_date,
            }
        )
    if not registry:
        raise ValueError("DART corp registry response has no usable rows")
    return dict(registry)


def _read_corp_registry_cache(now: float) -> dict[str, list[dict[str, str]]] | None:
    try:
        if now - DART_CORP_REGISTRY_CACHE_PATH.stat().st_mtime > (
            DART_CORP_REGISTRY_TTL_SECONDS
        ):
            return None
        value = json.loads(DART_CORP_REGISTRY_CACHE_PATH.read_text(encoding="utf-8"))
        if not isinstance(value, dict) or not value:
            return None
        if any(
            not isinstance(name, str)
            or not isinstance(entries, list)
            or any(
                not isinstance(entry, dict)
                or any(
                    not isinstance(entry.get(field, ""), str)
                    for field in ("corp_code", "stock_code", "modify_date")
                )
                for entry in entries
            )
            for name, entries in value.items()
        ):
            return None
        return value
    except (OSError, ValueError, TypeError):
        return None


def _write_corp_registry_cache(
    registry: dict[str, list[dict[str, str]]],
) -> None:
    DART_CORP_REGISTRY_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=".dart_corp_registry_",
        suffix=".tmp",
        dir=DART_CORP_REGISTRY_CACHE_PATH.parent,
    )
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(registry, handle, ensure_ascii=False, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, DART_CORP_REGISTRY_CACHE_PATH)
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise


def _load_dart_corp_registry_sync(
    api_key: str,
) -> dict[str, list[dict[str, str]]] | None:
    """Load the official corpCode registry without exposing request failures."""
    try:
        with _corp_registry_lock():
            cached = _read_corp_registry_cache(time.time())
            if cached is not None:
                return cached
            from app.services.disclosures.dart import _opendartreader

            fetcher = _opendartreader("OpenDartReaderCorpCodesFetcher")
            if fetcher is None:
                raise RuntimeError("DART registry client unavailable")
            registry = _registry_from_frame(fetcher(api_key))
            _write_corp_registry_cache(registry)
            return registry
    except Exception:
        # OpenDartReader exceptions can contain the API key in their URL. Never
        # log or propagate the exception or its chain from this boundary.
        logger.warning("DART corp registry unavailable")
        return None


async def fetch_dart_corp_registry() -> dict[str, list[dict[str, str]]] | None:
    """Return the cached official corpCode registry, or None on any failure."""
    api_key = settings.opendart_api_key
    if not api_key:
        return None
    return await asyncio.to_thread(_load_dart_corp_registry_sync, api_key)


def _list_page_rows(payload: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
    """Return ``(rows, total_pages)`` for one validated ``list.json`` page."""
    from app.services.market_events.dart_capital import DartDetailError

    items = payload.get("list")
    if not isinstance(items, list):
        raise DartDetailError(
            "OpenDART filing list has no list field", failure_code="bad_response"
        )
    rows: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            raise DartDetailError(
                "OpenDART filing list row is not an object", failure_code="bad_response"
            )
        rows.append({str(key): value for key, value in item.items()})
    try:
        total_pages = int(payload.get("total_page"))
    except (TypeError, ValueError):
        raise DartDetailError(
            "OpenDART filing list has no page count", failure_code="bad_response"
        ) from None
    if total_pages < 0 or (total_pages == 0 and rows):
        raise DartDetailError(
            "OpenDART filing list page count contradicts its rows",
            failure_code="bad_response",
        )
    return rows, total_pages


async def fetch_dart_filings_for_date(
    target_date: date,
    *,
    before_request: Callable[[], Awaitable[None]] | None = None,
) -> list[dict[str, Any]]:
    """Return every DART filing received on one day, from the official list API.

    A day with no filings (status 013) returns ``[]``; the caller decides what an
    empty day means (hk 3845 pending rule). Each paged request goes through the
    closed-error client, so failures arrive with a ``failure_code``. Rows are
    de-duplicated by receipt number: the list can shift while it is paged.

    ``before_request`` is awaited before every list-page request, so a caller can
    budget and pace the HTTP requests themselves (hk 6408 review), not one call
    per day.

    An empty page before the reported last page is a contradiction and fails
    with ``bad_response``; it is never read as the end of the list.

    The official JSON API has no on-disk page cache, so there is no cache switch
    to manage here (the scraper's ``docs_cache`` problem no longer exists).
    """
    from app.services.market_events.dart_capital import (
        DartDetailError,
        request_list_page,
    )

    day = target_date.strftime("%Y%m%d")
    rows: list[dict[str, Any]] = []
    page = 1
    while True:
        # before_request runs before every HTTP attempt inside request_list_page,
        # including 020 retries, so the budget counts real requests (hk 6408 r8).
        payload = await request_list_page(
            bgn_de=day,
            end_de=day,
            page_no=str(page),
            page_count=str(DART_LIST_PAGE_COUNT),
            before_http=before_request,
        )
        if payload is None:
            if page > 1:
                # Page 1 declared more pages, so "no data" here is a contradiction.
                raise DartDetailError(
                    "OpenDART filing list answered no data past its reported pages",
                    failure_code="bad_response",
                )
            break
        page_rows, total_pages = _list_page_rows(payload)
        if not page_rows and page < total_pages:
            raise DartDetailError(
                "OpenDART filing list ended before its reported page count",
                failure_code="bad_response",
            )
        rows.extend(page_rows)
        if page >= total_pages:
            break
        if page >= DART_LIST_MAX_PAGES:
            raise DartDetailError(
                "OpenDART filing list exceeds the page limit",
                failure_code="bad_response",
            )
        page += 1

    seen: set[str] = set()
    unique: list[dict[str, Any]] = []
    for row in rows:
        receipt = str(row.get("rcept_no") or "").strip()
        if receipt and receipt in seen:
            continue
        seen.add(receipt)
        unique.append(row)
    return unique


# The scrape pages until it has collected the row count the server declared on
# page 1; SCRAPE_CEILING_PAGES is only a defensive hard cap, never the expected
# page count. Completeness is judged by coverage: every official receipt
# number must appear in the scrape.
SCRAPE_CEILING_PAGES = 99


@dataclass(frozen=True)
class _ScrapePage:
    """One parsed ``search.ax`` page.

    ``declared_total`` is the row count the server reports in the page header
    (``txtCB``); ``empty`` marks the explicit "no results" fragment.
    """

    declared_total: int | None
    rows: tuple[tuple[str, str | None], ...]
    empty: bool


def _parse_receipt_page(html: str) -> _ScrapePage:
    """Parse one search.ax page into ``(rcept_no, HH:MM|None)`` rows.

    Any structural surprise (no result table on a non-empty page, a page with
    neither rows nor the declared count) raises so the caller retries or
    fails the read instead of accepting a truncated list (hk 7434).
    """
    from bs4 import BeautifulSoup

    if _DART_EMPTY_PAGE in html:
        return _ScrapePage(declared_total=None, rows=(), empty=True)
    soup = BeautifulSoup(html, features="lxml")
    declared = None
    tag = soup.find(id="txtCB")
    if tag is not None:
        text = tag.get_text(strip=True)
        if _TOTAL_COUNT_RE.fullmatch(text):
            declared = int(text.replace(",", ""))
    table = soup.table
    tbody = table.tbody if table is not None else None
    if tbody is None:
        raise ValueError("DART receipt page has no result table")
    rows: list[tuple[str, str | None]] = []
    for tr in tbody.find_all("tr"):
        link = tr.find("a", href=_RECEIPT_LINK_RE)
        if link is None:
            continue
        match = _RECEIPT_LINK_RE.search(link["href"])
        if match is None:
            continue
        tds = tr.find_all("td")
        hhmm = tds[0].get_text(strip=True) if tds else ""
        rows.append((match.group(1), hhmm if _HHMM_RE.fullmatch(hhmm) else None))
    if not rows and declared is None:
        raise ValueError("DART receipt page has neither rows nor a row count")
    return _ScrapePage(declared_total=declared, rows=tuple(rows), empty=False)


def _fetch_receipt_page(select_date: str, page: int) -> _ScrapePage:
    import httpx

    response = httpx.get(
        DART_RECEIPT_SEARCH_URL,
        params={
            "selectDate": select_date,
            "pageGrouping": "A",
            "currentPage": str(page),
        },
        headers={"User-Agent": DART_SCRAPE_USER_AGENT},
        timeout=DART_SCRAPE_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    return _parse_receipt_page(response.text)


def scrape_dart_receipts_for_date(target_date: date) -> list[tuple[str, str | None]]:
    """Scrape the day's receipt list: ``[(rcept_no, HH:MM|None), ...]``.

    Synchronous; run inside ``asyncio.to_thread``. Pages are fetched until the
    server-declared row count is reached or a page returns the explicit empty
    fragment after that count is satisfied. A page that errors, returns the
    empty fragment early, or comes back unreadable is retried
    ``DART_SCRAPE_PAGE_ATTEMPTS`` times; the read then raises so the day stays
    retryable rather than silently truncated (hk 7434). No API key and no
    on-disk cache.
    """
    select_date = target_date.strftime("%Y.%m.%d")
    collected: list[tuple[str, str | None]] = []
    declared: int | None = None
    page = 1
    while page <= SCRAPE_CEILING_PAGES:
        parsed: _ScrapePage | None = None
        for _attempt in range(DART_SCRAPE_PAGE_ATTEMPTS):
            try:
                parsed = _fetch_receipt_page(select_date, page)
            except Exception:
                parsed = None
            if parsed is not None and (
                declared is None or not parsed.empty or len(collected) >= declared
            ):
                break
            parsed = None
            time.sleep(DART_SCRAPE_PAGE_SLEEP_SECONDS)
        if parsed is None:
            raise RuntimeError("DART receipt page never answered")
        if page == 1:
            if parsed.empty:
                return []
            declared = parsed.declared_total
            if declared is None:
                raise RuntimeError("DART receipt page did not declare a row count")
        if parsed.empty:
            # Clean end only once the declared count is already collected; an
            # early empty page was retried above and never reaches here unless
            # every attempt failed (handled by the ``parsed is None`` branch).
            break
        collected.extend(parsed.rows)
        if declared is not None and len(collected) >= declared:
            break
        page += 1
        time.sleep(DART_SCRAPE_PAGE_SLEEP_SECONDS)
    if declared is not None and len(collected) < declared:
        raise RuntimeError("DART receipt list ended before its declared count")
    return collected


@dataclass(frozen=True)
class ReceiptTimeRead:
    """One receipt-time scrape of a day.

    ``times`` holds the usable timed receipts. ``receipts`` is every distinct
    receipt number the scrape returned, timed or not, so the caller can check the
    scrape covers the official list.
    """

    times: dict[str, str]
    receipts: frozenset[str]
    scrape_rows: int


async def read_dart_receipt_times_for_date(target_date: date) -> ReceiptTimeRead | None:
    """Read the day's receipt-list scrape once. ``None`` when the read failed.

    Every attempt reads fresh pages; there is no on-disk cache. The exception
    class name is logged; the message is not, because a scrape error can carry
    the request URL.
    """
    iso = target_date.isoformat()

    def read_sync() -> ReceiptTimeRead:
        scraped = scrape_dart_receipts_for_date(target_date)
        # Occurrences of one receipt number that agree on the usable time are the
        # same filing seen on two pages (the list shifts while paged). Only
        # conflicting usable times make a receipt ambiguous.
        usable_by_receipt: dict[str, set[str]] = {}
        for receipt, hhmm in scraped:
            if not receipt:
                continue
            usable_by_receipt.setdefault(receipt, set())
            if hhmm is not None:
                # Stored text keeps the seconds form the earlier list_date_ex
                # scrape produced ("YYYY-MM-DD HH:MM:SS").
                usable_by_receipt[receipt].add(f"{iso} {hhmm}:00")
        times = {
            receipt: next(iter(usable))
            for receipt, usable in usable_by_receipt.items()
            if len(usable) == 1
        }
        return ReceiptTimeRead(
            times=times,
            receipts=frozenset(usable_by_receipt),
            scrape_rows=len(scraped),
        )

    try:
        return await asyncio.to_thread(read_sync)
    except Exception as exc:
        logger.warning(
            "DART receipt-time enrichment unavailable (%s); rows stay date-only",
            type(exc).__name__,
        )
        return None


def scrape_covers(read: ReceiptTimeRead, expected_receipts: frozenset[str]) -> bool:
    """True when the scrape saw every official receipt number of the day."""
    return expected_receipts <= read.receipts


async def fetch_dart_receipt_times_for_date(
    target_date: date,
    *,
    expected_receipts: frozenset[str] | None = None,
) -> dict[str, str] | None:
    """Timed receipts for the ingestion path; ``None`` when they are not known.

    ``None`` covers a failed read and a scrape that does not cover every expected
    official receipt (the list was truncated, or the scrape is short). The official
    rows are still stored date-only, and the caller keeps the day pending
    (``receipt_time_unavailable``), so the next run re-reads it (hk 6408).
    """
    read = await read_dart_receipt_times_for_date(target_date)
    if read is None:
        return None
    if expected_receipts is not None and not scrape_covers(read, expected_receipts):
        logger.warning(
            "DART receipt-time scrape does not cover the official list; day stays pending"
        )
        return None
    return read.times


def join_receipt_times(
    rows: list[dict[str, Any]], times: dict[str, str]
) -> tuple[list[dict[str, Any]], int]:
    """Apply scraped receipt times to official rows, by exact receipt number.

    Only official ``rows`` are returned: a scraped receipt with no official row is
    never inserted. A time is applied only when its date equals the row's own
    official receipt date. Returns ``(rows, applied_count)``.
    """
    applied = 0
    joined: list[dict[str, Any]] = []
    for row in rows:
        receipt = str(row.get("rcept_no") or "").strip()
        official_day = str(row.get("rcept_dt") or "").strip()[:8]
        timed = times.get(receipt)
        if timed and timed[:10].replace("-", "") == official_day:
            joined.append({**row, "rcept_dt": timed})
            applied += 1
        else:
            joined.append(row)
    return joined, applied
