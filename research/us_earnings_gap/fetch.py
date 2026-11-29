"""Event fetchers: Benzinga earnings calendar and SEC EDGAR 8-K item 2.02 filings.

Both write a raw JSON document under an artifact directory (never the repo).
Both refuse before any network call when their credential is missing, and name
only the environment variable, never its value.

* Benzinga goes through the repo's existing `BenzingaCalendarClient`
  (`app/services/benzinga_calendars/client.py`), key from BENZINGA_API_KEY.
* SEC uses stdlib HTTP against the official `data.sec.gov` submissions JSON and
  `www.sec.gov` ticker map, with a declared User-Agent from SEC_EDGAR_USER_AGENT
  and a bounded request interval. Redirects are refused.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import urllib.error
import urllib.request
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

from .constants import SEC_FORM, SEC_ITEM

BENZINGA_KEY_ENV = "BENZINGA_API_KEY"
SEC_USER_AGENT_ENV = "SEC_EDGAR_USER_AGENT"
SEC_TICKER_MAP_URL = "https://www.sec.gov/files/company_tickers.json"
SEC_SUBMISSIONS_HOST = "https://data.sec.gov/submissions/"
SEC_ALLOWED_HOSTS = frozenset({"www.sec.gov", "data.sec.gov"})
SEC_MIN_INTERVAL_SECONDS = (
    0.15  # about 6-7 requests per second, below the 10/s fair-access limit
)
BENZINGA_EARNINGS_PATH = "/api/v2.1/calendar/earnings"


class MissingCredential(RuntimeError):
    """A required environment variable is empty. The message names it only."""


class SecFetchError(RuntimeError):
    """An SEC request failed or returned an unexpected shape."""


def utc_now_iso() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def require_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise MissingCredential(f"{name} is not set on this host; nothing was fetched")
    return value


def _year_windows(start: date, end: date) -> list[tuple[date, date]]:
    windows: list[tuple[date, date]] = []
    for year in range(start.year, end.year + 1):
        lo = max(start, date(year, 1, 1))
        hi = min(end, date(year, 12, 31))
        windows.append((lo, hi))
    return windows


def fetch_benzinga_earnings(
    out_path: Path, *, start: date, end: date
) -> dict[str, object]:
    """Fetch Benzinga earnings per calendar year and write one snapshot each.

    The repository's default-off gate (BENZINGA_CALENDARS_ENABLED, exact "true")
    is checked first, before the key is read and before the client is built.
    """
    from app.services.benzinga_http import require_calendars_enabled

    require_calendars_enabled()  # raises BenzingaGateOff; no network, no key read
    api_key = require_env(BENZINGA_KEY_ENV)
    from app.services.benzinga_calendars.client import BenzingaCalendarClient

    client = BenzingaCalendarClient(api_key=api_key)
    snapshots: list[dict[str, object]] = []
    for lo, hi in _year_windows(start, end):
        rows = asyncio.run(client.fetch("earnings", from_date=lo, to_date=hi))
        snapshots.append(
            {
                "fetched_at": utc_now_iso(),
                "window": [lo.isoformat(), hi.isoformat()],
                "rows": rows,
            }
        )
    doc: dict[str, object] = {
        "provider": "benzinga",
        "endpoint": BENZINGA_EARNINGS_PATH,
        "window": [start.isoformat(), end.isoformat()],
        "snapshots": snapshots,
    }
    _write_json(out_path, doc)
    return {
        "out": str(out_path),
        "snapshots": len(snapshots),
        "rows": sum(len(s["rows"]) for s in snapshots),
    }  # type: ignore[arg-type]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: object, **kwargs: object) -> None:  # noqa: D401
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


def _get_json(url: str, user_agent: str) -> object:
    from urllib.parse import urlparse

    host = urlparse(url).hostname or ""
    if host not in SEC_ALLOWED_HOSTS or not url.startswith("https://"):
        raise SecFetchError(f"refusing non-SEC host {host!r}")
    request = urllib.request.Request(
        url, headers={"User-Agent": user_agent, "Accept": "application/json"}
    )
    try:
        with _OPENER.open(request, timeout=30) as response:
            if response.status != 200:
                raise SecFetchError(f"HTTP {response.status} from SEC")
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise SecFetchError(f"HTTP {exc.code} from SEC") from None
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise SecFetchError(f"{type(exc).__name__} fetching SEC data") from None


@dataclass
class _Pacer:
    last: float = 0.0

    def wait(self) -> None:
        delta = time.monotonic() - self.last
        if delta < SEC_MIN_INTERVAL_SECONDS:
            time.sleep(SEC_MIN_INTERVAL_SECONDS - delta)
        self.last = time.monotonic()


def _recent_rows(block: dict[str, object]) -> list[dict[str, object]]:
    keys = ("form", "items", "filingDate", "acceptanceDateTime", "accessionNumber")
    arrays = {k: block.get(k) for k in keys}
    if not all(isinstance(v, list) for v in arrays.values()):
        raise SecFetchError("submissions block missing parallel arrays")
    count = len(arrays["form"])  # type: ignore[arg-type]
    return [{k: arrays[k][i] for k in keys} for i in range(count)]  # type: ignore[index]


def fetch_sec_8k_2_02(
    symbols: Iterable[str],
    out_path: Path,
    *,
    start: date,
    end: date,
    user_agent: str | None = None,
) -> dict[str, object]:
    """Fetch 8-K filings with item 2.02 for each symbol's CIK, within [start, end]."""
    agent = user_agent if user_agent is not None else require_env(SEC_USER_AGENT_ENV)
    pacer = _Pacer()
    ticker_map_raw = _get_json(SEC_TICKER_MAP_URL, agent)
    if not isinstance(ticker_map_raw, dict):
        raise SecFetchError("ticker map has an unexpected shape")
    by_ticker = {
        str(v.get("ticker", "")).upper(): int(v["cik_str"])
        for v in ticker_map_raw.values()
        if isinstance(v, dict) and "cik_str" in v
    }

    filings: list[dict[str, object]] = []
    unmapped: list[str] = []
    for symbol in sorted({s.strip().upper() for s in symbols if s.strip()}):
        sec_ticker = symbol.replace(".", "-")
        cik = by_ticker.get(sec_ticker)
        if cik is None:
            unmapped.append(symbol)
            continue
        pacer.wait()
        submissions = _get_json(f"{SEC_SUBMISSIONS_HOST}CIK{cik:010d}.json", agent)
        if not isinstance(submissions, dict):
            raise SecFetchError(f"submissions for {symbol} have an unexpected shape")
        blocks = [submissions.get("filings", {}).get("recent", {})]  # type: ignore[union-attr]
        for extra in submissions.get("filings", {}).get("files", []):  # type: ignore[union-attr]
            pacer.wait()
            page = _get_json(f"{SEC_SUBMISSIONS_HOST}{extra['name']}", agent)
            if isinstance(page, dict):
                blocks.append(page)
        for block in blocks:
            for row in _recent_rows(block):  # type: ignore[arg-type]
                if row["form"] != SEC_FORM or not isinstance(row["filingDate"], str):
                    continue
                filed = date.fromisoformat(row["filingDate"])
                if not (start <= filed <= end):
                    continue
                items = str(row["items"] or "")
                if SEC_ITEM not in {p.strip() for p in items.split(",")}:
                    continue
                filings.append(
                    {
                        "ticker": symbol,
                        "cik": cik,
                        "form": row["form"],
                        "items": items,
                        "accessionNumber": row["accessionNumber"],
                        "filingDate": row["filingDate"],
                        "acceptanceDateTime": row["acceptanceDateTime"],
                    }
                )
    doc: dict[str, object] = {
        "provider": "sec_edgar",
        "form": SEC_FORM,
        "items_filter": SEC_ITEM,
        "window": [start.isoformat(), end.isoformat()],
        "fetched_at": utc_now_iso(),
        "unmapped_symbols": unmapped,
        "filings": filings,
    }
    _write_json(out_path, doc)
    return {
        "out": str(out_path),
        "filings": len(filings),
        "unmapped_symbols": len(unmapped),
    }


def _write_json(path: Path, doc: dict[str, object]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(doc, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)
