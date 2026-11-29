"""Write-once downloader for public Binance archive files."""

from __future__ import annotations

import csv
import fcntl
import hashlib
import io
import json
import os
import re
import tempfile
import zipfile
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from research.crypto_universe.public_http import (
    ALLOWED_ENDPOINTS,
    Fetch,
    make_urllib_fetch,
    with_retries,
)

ARCHIVE_BASE = "https://data.binance.vision"
# Archive-only additions to the shared public allowlist: the USD-M 1h trade and
# mark-price monthly shards. The shared list (crypto_universe) is not widened.
ARCHIVE_ENDPOINTS: dict[str, tuple[str, ...]] = {
    **ALLOWED_ENDPOINTS,
    "data.binance.vision": (
        *ALLOWED_ENDPOINTS["data.binance.vision"],
        "/data/futures/um/monthly/klines/",
        "/data/futures/um/monthly/markPriceKlines/",
    ),
}
Kind = Literal[
    "klines_1m",
    "aggTrades",
    "fundingRate",
    "um_klines_1h",
    "um_markPriceKlines_1h",
]
# Spot kinds (klines_1m, aggTrades) and USD-M futures kinds. ``fundingRate`` is
# the USD-M series and predates the futures kinds. The USD-M kinds are monthly
# only; the research carver baseline reads them through ``reader.py``.
KINDS: tuple[Kind, ...] = (
    "klines_1m",
    "aggTrades",
    "fundingRate",
    "um_klines_1h",
    "um_markPriceKlines_1h",
)
_SYMBOL = re.compile(r"^[A-Z0-9]{1,30}$")
_MONTH = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


class BinanceArchiveError(RuntimeError):
    """An archive download, checksum, or publication failed closed."""


class BinanceArchiveUnavailable(BinanceArchiveError):
    """The requested archive shard has not been published yet (HTTP 404)."""


@dataclass(frozen=True)
class PublishedArchive:
    kind: Kind
    symbol: str
    period: str
    path: Path
    url: str
    sha256: str
    bytes: int
    rows: int | None
    fetched_at: str
    action: Literal["downloaded", "already_present", "deferred"]


def _month_start(value: str) -> date:
    if not _MONTH.fullmatch(value):
        raise ValueError(f"invalid YYYY-MM month: {value}")
    return date.fromisoformat(value + "-01")


def _month_iter(start: str, end: str) -> list[str]:
    first, last = _month_start(start), _month_start(end)
    if first > last:
        raise ValueError("--from must not be after --to")
    months: list[str] = []
    cursor = first
    while cursor <= last:
        months.append(cursor.strftime("%Y-%m"))
        cursor = date(cursor.year + (cursor.month == 12), cursor.month % 12 + 1, 1)
    return months


def _source(kind: Kind, symbol: str, period: str, *, daily: bool = False) -> str:
    sym = quote(symbol, safe="")
    if kind == "klines_1m":
        cadence = "daily" if daily else "monthly"
        suffix = f"{sym}-1m-{period}.zip"
        path = f"data/spot/{cadence}/klines/{sym}/1m/{suffix}"
    elif kind == "aggTrades":
        path = f"data/spot/monthly/aggTrades/{sym}/{sym}-aggTrades-{period}.zip"
    elif kind == "um_klines_1h":
        path = f"data/futures/um/monthly/klines/{sym}/1h/{sym}-1h-{period}.zip"
    elif kind == "um_markPriceKlines_1h":
        path = f"data/futures/um/monthly/markPriceKlines/{sym}/1h/{sym}-1h-{period}.zip"
    else:
        path = (
            f"data/futures/um/monthly/fundingRate/{sym}/{sym}-fundingRate-{period}.zip"
        )
    return f"{ARCHIVE_BASE}/{path}"


def _get(fetch: Fetch, url: str) -> bytes:
    response = fetch(url)
    if response.status == 404:
        raise BinanceArchiveUnavailable(f"HTTP 404 for {url}")
    if response.status != 200:
        raise BinanceArchiveError(f"HTTP {response.status} for {url}")
    return response.body


def _verified_zip(fetch: Fetch, kind: Kind, url: str) -> tuple[bytes, str, int | None]:
    checksum_text = _get(fetch, url + ".CHECKSUM").decode("ascii", errors="strict")
    tokens = checksum_text.split()
    if not tokens or not re.fullmatch(r"[0-9a-fA-F]{64}", tokens[0]):
        raise BinanceArchiveError(f"invalid SHA-256 checksum for {url}")
    body = _get(fetch, url)
    digest = hashlib.sha256(body).hexdigest()
    if digest != tokens[0].lower():
        raise BinanceArchiveError(f"checksum mismatch for {url}")
    try:
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            members = [name for name in archive.namelist() if name.endswith(".csv")]
            if not members:
                raise BinanceArchiveError(f"archive has no CSV: {url}")
            rows: int | None = None
            if kind != "aggTrades":
                rows = 0
                for name in members:
                    with archive.open(name) as stream:
                        rows += sum(
                            1
                            for row in csv.reader(
                                io.TextIOWrapper(stream, encoding="utf-8")
                            )
                            if row and row[0].strip().isdigit()
                        )
    except (zipfile.BadZipFile, UnicodeDecodeError) as exc:
        raise BinanceArchiveError(f"corrupt archive: {url}") from exc
    return body, digest, rows


def _manifest_records(manifest: Path) -> dict[str, dict[str, object]]:
    if not manifest.exists():
        return {}
    records: dict[str, dict[str, object]] = {}
    for line in manifest.read_text(encoding="utf-8").splitlines():
        try:
            record = json.loads(line)
            records[str(record["path"])] = record
        except (json.JSONDecodeError, KeyError, TypeError):
            continue
    return records


def _append_manifest(manifest: Path, record: dict[str, object]) -> None:
    manifest.parent.mkdir(parents=True, exist_ok=True)
    payload = (
        json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode()
    fd = os.open(manifest, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        size = os.fstat(fd).st_size
        if size and os.pread(fd, 1, size - 1) != b"\n":
            os.write(fd, b"\n")
        view = memoryview(payload)
        while view:
            view = view[os.write(fd, view) :]
        os.fsync(fd)
    finally:
        os.close(fd)


def _publish(path: Path, body: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".part", dir=path.parent
    )
    temp = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        # link is an atomic no-replace publish; a partial download is never visible.
        os.link(temp, path)
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        temp.unlink(missing_ok=True)


def _artifact_path(root: Path, kind: Kind, symbol: str, period: str) -> Path:
    return root / "binance" / kind / symbol / f"{period}.zip"


def _fetch_one(
    root: Path,
    kind: Kind,
    symbol: str,
    period: str,
    *,
    fetch: Fetch,
    daily: bool = False,
) -> PublishedArchive:
    path = _artifact_path(root, kind, symbol, period)
    manifest = root / "binance" / "manifest.jsonl"
    relpath = path.relative_to(root).as_posix()
    url = _source(kind, symbol, period, daily=daily)
    prior = _manifest_records(manifest).get(relpath)
    if path.exists():
        body = path.read_bytes()
        digest = hashlib.sha256(body).hexdigest()
        if prior is not None:
            if digest != prior.get("sha256"):
                raise BinanceArchiveError(f"published archive hash mismatch: {relpath}")
        else:
            # A process can stop after the atomic file publish but before the
            # manifest append. Confirm the existing bytes against the remote
            # checksum without downloading the archive again.
            checksum = (
                _get(fetch, url + ".CHECKSUM").decode("ascii", errors="strict").split()
            )
            if not checksum or not re.fullmatch(r"[0-9a-fA-F]{64}", checksum[0]):
                raise BinanceArchiveError(f"invalid SHA-256 checksum for {url}")
            if digest != checksum[0].lower():
                raise BinanceArchiveError(
                    f"unmanifested archive fails checksum: {relpath}"
                )
            stat = path.stat()
            _append_manifest(
                manifest,
                {
                    "url": url,
                    "sha256": digest,
                    "bytes": stat.st_size,
                    "rows": None,
                    "fetched_at": datetime.fromtimestamp(
                        stat.st_mtime, UTC
                    ).isoformat(),
                    "kind": kind,
                    "symbol": symbol,
                    "period": period,
                    "path": relpath,
                },
            )
        return PublishedArchive(
            kind,
            symbol,
            period,
            path,
            url,
            digest,
            len(body),
            None,
            "",
            "already_present",
        )

    body, digest, rows = _verified_zip(fetch, kind, url)
    _publish(path, body)
    fetched_at = datetime.now(UTC).isoformat()
    _append_manifest(
        manifest,
        {
            "url": url,
            "sha256": digest,
            "bytes": len(body),
            "rows": rows,
            "fetched_at": fetched_at,
            "kind": kind,
            "symbol": symbol,
            "period": period,
            "path": relpath,
        },
    )
    return PublishedArchive(
        kind,
        symbol,
        period,
        path,
        url,
        digest,
        len(body),
        rows,
        fetched_at,
        "downloaded",
    )


def _deferred(root: Path, kind: Kind, symbol: str, month: str) -> PublishedArchive:
    path = _artifact_path(root, kind, symbol, month)
    return PublishedArchive(
        kind,
        symbol,
        month,
        path,
        _source(kind, symbol, month),
        "",
        0,
        None,
        "",
        "deferred",
    )


def _month_days(month: str, *, through: date) -> list[date]:
    first = _month_start(month)
    next_month = date(first.year + (first.month == 12), first.month % 12 + 1, 1)
    last = min(next_month - timedelta(days=1), through)
    days: list[date] = []
    cursor = first
    while cursor <= last:
        days.append(cursor)
        cursor += timedelta(days=1)
    return days


def _fetch_daily_klines_month(
    root: Path,
    symbol: str,
    month: str,
    *,
    fetch: Fetch,
    through: date,
) -> list[PublishedArchive]:
    return [
        _fetch_one(
            root,
            "klines_1m",
            symbol,
            day.isoformat(),
            fetch=fetch,
            daily=True,
        )
        for day in _month_days(month, through=through)
    ]


def _first_monday(month: str) -> date:
    first = _month_start(month)
    return first + timedelta(days=(7 - first.weekday()) % 7)


def fetch_archives(
    root: Path,
    symbols: list[str],
    start_month: str,
    end_month: str,
    kinds: list[Kind],
    *,
    fetch: Fetch | None = None,
    today_utc: date | None = None,
) -> list[PublishedArchive]:
    """Fetch requested month archives. Current-month klines use daily files."""
    months = _month_iter(start_month, end_month)
    if not symbols or any(not _SYMBOL.fullmatch(symbol) for symbol in symbols):
        raise ValueError(
            "symbols must be comma-separated uppercase ASCII Binance symbols"
        )
    if not kinds or any(kind not in KINDS for kind in kinds):
        raise ValueError(f"kinds must be selected from {KINDS}")
    root = root.expanduser().resolve()
    repository = Path(__file__).resolve().parents[2]
    if root == repository or root.is_relative_to(repository):
        raise ValueError("archive root must be outside the git checkout")
    today = today_utc or datetime.now(UTC).date()
    current_month = today.strftime("%Y-%m")
    current_start = _month_start(current_month)
    previous_month = (current_start - timedelta(days=1)).strftime("%Y-%m")
    monthly_ready_at = _first_monday(current_month)
    if _month_start(end_month) > current_start:
        raise ValueError("--to must not be after the current UTC month")
    client = (
        with_retries(make_urllib_fetch(endpoints=ARCHIVE_ENDPOINTS))
        if fetch is None
        else fetch
    )
    root.mkdir(parents=True, exist_ok=True)
    lock_path = root / "binance" / ".archive.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        results: list[PublishedArchive] = []
        for kind in kinds:
            for symbol in symbols:
                for month in months:
                    if kind == "klines_1m" and month == current_month:
                        results.extend(
                            _fetch_daily_klines_month(
                                root,
                                symbol,
                                month,
                                fetch=client,
                                through=today - timedelta(days=1),
                            )
                        )
                        continue
                    if month == current_month:
                        results.append(_deferred(root, kind, symbol, month))
                        continue
                    if month == previous_month and today < monthly_ready_at:
                        if kind == "klines_1m":
                            results.extend(
                                _fetch_daily_klines_month(
                                    root,
                                    symbol,
                                    month,
                                    fetch=client,
                                    through=date.max,
                                )
                            )
                        else:
                            results.append(_deferred(root, kind, symbol, month))
                        continue
                    try:
                        results.append(
                            _fetch_one(root, kind, symbol, month, fetch=client)
                        )
                    except BinanceArchiveUnavailable:
                        if month != previous_month or today > monthly_ready_at:
                            raise
                        if kind == "klines_1m":
                            results.extend(
                                _fetch_daily_klines_month(
                                    root,
                                    symbol,
                                    month,
                                    fetch=client,
                                    through=date.max,
                                )
                            )
                        else:
                            results.append(_deferred(root, kind, symbol, month))
        return results
    finally:
        os.close(lock_fd)
