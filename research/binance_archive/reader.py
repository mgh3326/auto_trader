"""Reader for checksum-manifested Binance 1-minute spot klines."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import zipfile
from datetime import date, datetime
from pathlib import Path
from typing import Any

import pandas as pd

from .archive import _SYMBOL

_MS_UPPER_BOUND = 10**14  # same Binance ms/us boundary as crypto_universe.
_COLUMNS = [
    "open_time",
    "open",
    "high",
    "low",
    "close",
    "volume",
    "quote_volume",
    "trades",
]


def _timestamp(value: str) -> pd.Timestamp:
    raw = int(value)
    unit = "us" if raw >= _MS_UPPER_BOUND else "ms"
    return pd.to_datetime(raw, unit=unit, utc=True)


def _utc_bound(value: date | datetime | str) -> pd.Timestamp:
    stamp = pd.Timestamp(value)
    if stamp.tzinfo is None:
        stamp = stamp.tz_localize("UTC")
    else:
        stamp = stamp.tz_convert("UTC")
    return stamp


def _read_csvs(path: Path) -> list[list[str]]:
    rows: list[list[str]] = []
    with zipfile.ZipFile(path) as archive:
        for name in sorted(n for n in archive.namelist() if n.endswith(".csv")):
            with archive.open(name) as stream:
                for row in csv.reader(io.TextIOWrapper(stream, encoding="utf-8")):
                    if not row or not row[0].strip().isdigit():
                        continue
                    if len(row) < 9 or not row[8].strip().isdigit():
                        raise ValueError(f"malformed Binance kline row in {path}")
                    rows.append(row)
    return rows


def _verified_paths(root: Path, symbol: str) -> list[Path]:
    directory = root / "binance" / "klines_1m" / symbol
    if not directory.exists():
        return []
    records: dict[str, dict[str, Any]] = {}
    manifest = root / "binance" / "manifest.jsonl"
    if manifest.exists():
        for line in manifest.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if row.get("kind") == "klines_1m" and row.get("symbol") == symbol:
                records[str(row.get("path"))] = row
    result: list[Path] = []
    for path in sorted(directory.glob("*.zip")):
        relpath = path.relative_to(root).as_posix()
        record = records.get(relpath)
        if record is None:
            raise ValueError(f"archive missing manifest entry: {relpath}")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest != record.get("sha256"):
            raise ValueError(f"archive sha256 does not match manifest: {relpath}")
        result.append(path)
    return result


def read_klines_1m(
    root: str | Path,
    symbol: str,
    start: date | datetime | str,
    end: date | datetime | str,
) -> pd.DataFrame:
    """Read bars in ``[start, end)`` as UTC OHLCV rows.

    ``start`` and ``end`` accept UTC dates/instants; timezone-naive values are
    interpreted as UTC. The archived Binance CSV values stay as exact strings.
    """
    if not _SYMBOL.fullmatch(symbol):
        raise ValueError("symbol must be uppercase ASCII alphanumeric")
    lower, upper = _utc_bound(start), _utc_bound(end)
    if lower >= upper:
        raise ValueError("start must be earlier than end")
    raw_rows = [
        row for path in _verified_paths(Path(root), symbol) for row in _read_csvs(path)
    ]
    records = [
        {
            "open_time": _timestamp(row[0]),
            "open": row[1],
            "high": row[2],
            "low": row[3],
            "close": row[4],
            "volume": row[5],
            "quote_volume": row[7],
            "trades": int(row[8]),
        }
        for row in raw_rows
    ]
    frame = pd.DataFrame.from_records(records, columns=_COLUMNS)
    if frame.empty:
        frame["open_time"] = pd.Series(dtype="datetime64[ns, UTC]")
        frame["trades"] = pd.Series(dtype="int64")
        return frame
    frame = frame.drop_duplicates(subset=["open_time"], keep="last").sort_values(
        "open_time"
    )
    frame = frame[(frame["open_time"] >= lower) & (frame["open_time"] < upper)]
    frame = frame.reset_index(drop=True)
    frame["open_time"] = pd.to_datetime(frame["open_time"], utc=True)
    frame["trades"] = frame["trades"].astype("int64")
    return frame
