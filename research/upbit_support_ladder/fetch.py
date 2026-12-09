"""Fetch Upbit KRW 1-minute candles into hashed files outside git (hk 8590).

GET only, no keys. Upbit creates no candle for a minute without trades, so a
market's file simply has no row for such minutes; nothing here fills or
interpolates them. Candle numbers are stored as the exact decimal text Upbit
sent. Per-market files are deterministic gzip CSV; their sha256, row counts and
a digest of every response page go into ``manifest.json``.
"""

from __future__ import annotations

import csv
import fcntl
import gzip
import hashlib
import io
import json
import tempfile
import threading
import time
import urllib.parse
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .public_http import Fetch

CANDLES_URL = "https://api.upbit.com/v1/candles/minutes/1"
CANDLES_15_URL = "https://api.upbit.com/v1/candles/minutes/15"
PAGE_SIZE = 200
MAX_PAGES_PER_MARKET = 6000
MANIFEST_FORMAT = "upbit-support-ladder-candles/v1"
CSV_HEADER = ("time_utc", "open", "high", "low", "close", "volume", "quote_volume")


class FetchError(RuntimeError):
    pass


class Pacer:
    """Thread-safe global spacing between Upbit requests."""

    def __init__(
        self,
        interval: float = 0.12,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.interval, self.clock, self.sleep = interval, clock, sleep
        self._lock = threading.Lock()
        self._next = 0.0

    def wait(self) -> None:
        with self._lock:
            now = self.clock()
            start = max(now, self._next)
            self._next = start + self.interval
        if start > now:
            self.sleep(start - now)


def iso_z(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def candles_url(market: str, to: datetime, unit: int = 1) -> str:
    base = CANDLES_URL if unit == 1 else CANDLES_15_URL
    query = {"market": market, "count": str(PAGE_SIZE), "to": iso_z(to)}
    return base + "?" + urllib.parse.urlencode(query)


@dataclass(frozen=True)
class Row:
    time_utc: str  # candle_date_time_utc, "YYYY-MM-DDTHH:MM:SS"
    open: str
    high: str
    low: str
    close: str
    volume: str
    quote_volume: str


def _num_text(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, str):
        raise FetchError(f"candle number was not preserved as text: {value!r}")
    float(value)  # raises ValueError for garbage
    return value


def parse_page(market: str, body: bytes, unit: int = 1) -> list[Row]:
    try:
        payload = json.loads(body, parse_float=str, parse_int=str)
    except ValueError as exc:
        raise FetchError(f"{market}: response is not JSON") from exc
    if not isinstance(payload, list):
        raise FetchError(f"{market}: candles response is not a list")
    rows: list[Row] = []
    for item in payload:
        if (
            not isinstance(item, dict)
            or item.get("market") != market
            or item.get("unit") not in (str(unit), unit)
        ):
            raise FetchError(f"{market}: malformed candle {item!r}")
        stamp = datetime.fromisoformat(item["candle_date_time_utc"]).replace(tzinfo=UTC)
        if int(stamp.timestamp()) % (unit * 60):
            raise FetchError(
                f"{market}: candle not on a {unit}-minute boundary {stamp}"
            )
        rows.append(
            Row(
                time_utc=stamp.strftime("%Y-%m-%dT%H:%M:%S"),
                open=_num_text(item["opening_price"]),
                high=_num_text(item["high_price"]),
                low=_num_text(item["low_price"]),
                close=_num_text(item["trade_price"]),
                volume=_num_text(item["candle_acc_trade_volume"]),
                quote_volume=_num_text(item["candle_acc_trade_price"]),
            )
        )
    return rows


def fetch_market(
    fetch: Fetch,
    market: str,
    start: datetime,
    end_exclusive: datetime,
    pacer: Pacer,
    unit: int = 1,
) -> tuple[list[Row], list[str]]:
    """Rows with ``start <= open time < end_exclusive`` (ascending) and page hashes."""
    by_time: dict[str, Row] = {}
    page_hashes: list[str] = []
    to = end_exclusive
    for _ in range(MAX_PAGES_PER_MARKET):
        pacer.wait()
        resp = fetch(candles_url(market, to, unit))
        if resp.status != 200:
            raise FetchError(f"{market}: HTTP {resp.status}")
        page_hashes.append(hashlib.sha256(resp.body).hexdigest())
        page = parse_page(market, resp.body, unit)
        if not page:
            break
        stamps = [datetime.fromisoformat(r.time_utc).replace(tzinfo=UTC) for r in page]
        earliest, latest = min(stamps), max(stamps)
        if latest >= to:
            raise FetchError(f"{market}: page is not strictly before 'to' ({to})")
        for row, when in zip(page, stamps, strict=True):
            if start <= when < end_exclusive:
                by_time[row.time_utc] = row
        if earliest <= start or len(page) < PAGE_SIZE:
            break
        to = earliest  # exclusive upper bound of the next page
    else:
        raise FetchError(f"{market}: more than {MAX_PAGES_PER_MARKET} pages")
    return [by_time[k] for k in sorted(by_time)], page_hashes


def rows_to_gzip_csv(rows: list[Row]) -> bytes:
    text = io.StringIO()
    writer = csv.writer(text, lineterminator="\n")
    writer.writerow(CSV_HEADER)
    for r in rows:
        writer.writerow(
            [r.time_utc, r.open, r.high, r.low, r.close, r.volume, r.quote_volume]
        )
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz:
        gz.write(text.getvalue().encode("utf-8"))
    return buf.getvalue()


def canonical_json(obj: Any) -> bytes:
    return (
        json.dumps(obj, sort_keys=True, indent=1, ensure_ascii=False).encode() + b"\n"
    )


def _write_atomic(path: Path, blob: bytes) -> None:
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        staged = Path(tmp.name)
        try:
            tmp.write(blob)
            tmp.close()
            staged.replace(path)
        finally:
            staged.unlink(missing_ok=True)


def collect(
    fetch: Fetch,
    root: Path,
    start: datetime,
    end_exclusive: datetime,
    *,
    markets: list[str],
    dataset: str,
    subdir: str = "candles1m",
    unit: int = 1,
    workers: int = 4,
    pacer: Pacer | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    progress: Callable[[str], None] = lambda _m: None,
) -> dict[str, Any]:
    """Fetch the given markets into ``root`` and write ``manifest.json``.

    Resumes only matching, verified files. A completed matching manifest keeps
    its original bytes (including fetched_at_utc).
    """
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".collect.lock").open("a") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        out_dir = root / subdir
        out_dir.mkdir(exist_ok=True)
        manifest_path = root / "manifest.json"
        identity = {
            "manifest_format": MANIFEST_FORMAT,
            "dataset": dataset,
            "source": f"{CANDLES_URL if unit == 1 else CANDLES_15_URL} (public GET, no keys)",
            "unit_minutes": unit,
            "window": {
                "start_utc": iso_z(start),
                "end_exclusive_utc": iso_z(end_exclusive),
            },
        }
        previous = (
            json.loads(manifest_path.read_bytes()) if manifest_path.exists() else None
        )
        if previous is not None and (
            any(previous.get(key) != value for key, value in identity.items())
            or set(previous["markets"]) | set(previous["failures"]) != set(markets)
        ):
            raise FetchError("existing manifest has a different collection identity")

        entries: dict[str, Any] = {}
        for market in markets:
            data_path = out_dir / f"{market}.csv.gz"
            meta_path = out_dir / f"{market}.meta.json"
            meta = previous["markets"].get(market) if previous is not None else None
            if meta is None and meta_path.exists():
                sidecar = json.loads(meta_path.read_bytes())
                if sidecar.get("collection") != identity:
                    raise FetchError(f"{market}: incompatible or unverified sidecar")
                meta = sidecar["entry"]
            if meta is None:
                if data_path.exists():
                    raise FetchError(f"{market}: candle file has no verified metadata")
                continue
            if (
                meta.get("market") != market
                or meta.get("file") != data_path.relative_to(root).as_posix()
                or not data_path.is_file()
            ):
                raise FetchError(
                    f"{market}: existing candle path does not match metadata"
                )
            with data_path.open("rb") as data:
                sha = hashlib.file_digest(data, "sha256").hexdigest()
            if sha != meta.get("sha256"):
                raise FetchError(
                    f"{market}: existing candle hash does not match metadata"
                )
            entries[market] = meta

        if (
            previous is not None
            and not previous["failures"]
            and len(entries) == len(markets)
        ):
            return previous

        pacer = pacer or Pacer()

        def one(market: str) -> tuple[str, dict[str, Any] | None, str | None]:
            try:
                rows, hashes = fetch_market(
                    fetch, market, start, end_exclusive, pacer, unit
                )
            except (FetchError, OSError, ValueError) as exc:
                return market, None, f"{type(exc).__name__}: {exc}"

            blob = rows_to_gzip_csv(rows)
            data_path = out_dir / f"{market}.csv.gz"
            meta = {
                "market": market,
                "file": data_path.relative_to(root).as_posix(),
                "sha256": hashlib.sha256(blob).hexdigest(),
                "rows": len(rows),
                "first_time_utc": rows[0].time_utc if rows else None,
                "last_time_utc": rows[-1].time_utc if rows else None,
                "pages": len(hashes),
                "page_digest_sha256": hashlib.sha256(
                    "\n".join(hashes).encode()
                ).hexdigest(),
            }
            _write_atomic(data_path, blob)
            _write_atomic(
                out_dir / f"{market}.meta.json",
                canonical_json({"collection": identity, "entry": meta}),
            )
            progress(f"{market} rows={len(rows)} pages={len(hashes)}")
            return market, meta, None

        failures: dict[str, str] = {}
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for market, meta, error in pool.map(
                one, [m for m in markets if m not in entries]
            ):
                if meta is not None:
                    entries[market] = meta
                elif error is not None:
                    failures[market] = error

        manifest = {
            **identity,
            "fetched_at_utc": iso_z(now()),
            "coverage_notes": [
                "A minute without trades has no candle and no row; gaps are not filled.",
                "Markets are fetched by name; none is chosen by its outcome.",
            ],
            "markets": entries,
            "failures": failures,
        }
        _write_atomic(manifest_path, canonical_json(manifest))
        return manifest


def expected_slots(start: datetime, end_exclusive: datetime, unit: int = 1) -> int:
    return int((end_exclusive - start) / timedelta(minutes=unit))
