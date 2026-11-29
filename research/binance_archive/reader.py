"""Reader for checksum-manifested Binance 1-minute spot klines."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import zipfile
from collections.abc import Iterator
from datetime import date, datetime
from pathlib import Path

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


def _period_interval(path: Path) -> tuple[pd.Timestamp, pd.Timestamp] | None:
    stem = path.stem
    if re.fullmatch(r"\d{4}-\d{2}", stem):
        first = pd.Timestamp(f"{stem}-01", tz="UTC")
        next_month = first + pd.offsets.MonthBegin(1)
        return first, next_month
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", stem):
        first = pd.Timestamp(stem, tz="UTC")
        return first, first + pd.Timedelta(days=1)
    return None


def _read_csvs(
    path: Path, lower: pd.Timestamp, upper: pd.Timestamp
) -> Iterator[dict[str, object]]:
    with zipfile.ZipFile(path) as archive:
        for name in sorted(n for n in archive.namelist() if n.endswith(".csv")):
            with archive.open(name) as stream:
                for row in csv.reader(io.TextIOWrapper(stream, encoding="utf-8")):
                    if not row or not row[0].strip().isdigit():
                        continue
                    if len(row) < 9 or not row[8].strip().isdigit():
                        raise ValueError(f"malformed Binance kline row in {path}")
                    open_time = _timestamp(row[0])
                    if lower <= open_time < upper:
                        yield {
                            "open_time": open_time,
                            "open": row[1],
                            "high": row[2],
                            "low": row[3],
                            "close": row[4],
                            "volume": row[5],
                            "quote_volume": row[7],
                            "trades": int(row[8]),
                        }


def _verified_paths(
    root: Path,
    symbol: str,
    lower: pd.Timestamp,
    upper: pd.Timestamp,
    kind: str = "klines_1m",
) -> list[Path]:
    directory = root / "binance" / kind / symbol
    if not directory.exists():
        return []
    records: dict[str, dict[str, object]] = {}
    manifest = root / "binance" / "manifest.jsonl"
    if manifest.exists():
        for line in manifest.read_text(encoding="utf-8").splitlines():
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if (
                isinstance(row, dict)
                and row.get("kind") == kind
                and row.get("symbol") == symbol
            ):
                records[str(row.get("path"))] = row
    result: list[Path] = []
    for path in sorted(directory.glob("*.zip")):
        interval = _period_interval(path)
        if interval is None or interval[0] >= upper or interval[1] <= lower:
            continue
        relpath = path.relative_to(root).as_posix()
        record = records.get(relpath)
        if record is None:
            raise ValueError(f"archive missing manifest entry: {relpath}")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest != record.get("sha256"):
            raise ValueError(f"archive sha256 does not match manifest: {relpath}")
        result.append(path)
    return result


def _read_funding_csvs(
    path: Path, lower: pd.Timestamp, upper: pd.Timestamp
) -> Iterator[dict[str, object]]:
    with zipfile.ZipFile(path) as archive:
        for name in sorted(n for n in archive.namelist() if n.endswith(".csv")):
            with archive.open(name) as stream:
                for row in csv.reader(io.TextIOWrapper(stream, encoding="utf-8")):
                    if not row or not row[0].strip().isdigit():
                        continue
                    if len(row) < 3 or not row[1].strip().isdigit():
                        raise ValueError(f"malformed Binance funding row in {path}")
                    calc_time = _timestamp(row[0])
                    if lower <= calc_time < upper:
                        yield {
                            "calc_time": calc_time,
                            "funding_interval_hours": int(row[1]),
                            "last_funding_rate": row[2].strip(),
                        }


def _read_bars(
    root: str | Path,
    kind: str,
    symbol: str,
    start: date | datetime | str,
    end: date | datetime | str,
) -> pd.DataFrame:
    if not _SYMBOL.fullmatch(symbol):
        raise ValueError("symbol must be uppercase ASCII alphanumeric")
    lower, upper = _utc_bound(start), _utc_bound(end)
    if lower >= upper:
        raise ValueError("start must be earlier than end")
    selected = _verified_paths(Path(root), symbol, lower, upper, kind)
    records = [record for path in selected for record in _read_csvs(path, lower, upper)]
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
    return _read_bars(root, "klines_1m", symbol, start, end)


def read_um_klines_1h(
    root: str | Path,
    symbol: str,
    start: date | datetime | str,
    end: date | datetime | str,
) -> pd.DataFrame:
    """USD-M futures 1h trade-price klines (contract prices, not spot)."""
    return _read_bars(root, "um_klines_1h", symbol, start, end)


def read_um_mark_klines_1h(
    root: str | Path,
    symbol: str,
    start: date | datetime | str,
    end: date | datetime | str,
) -> pd.DataFrame:
    """USD-M futures 1h mark-price klines. Volume columns are zero by design."""
    return _read_bars(root, "um_markPriceKlines_1h", symbol, start, end)


def read_um_funding(
    root: str | Path,
    symbol: str,
    start: date | datetime | str,
    end: date | datetime | str,
) -> pd.DataFrame:
    """USD-M funding settlements with ``calc_time`` in ``[start, end)``.

    ``last_funding_rate`` is kept as the archived decimal string.
    """
    if not _SYMBOL.fullmatch(symbol):
        raise ValueError("symbol must be uppercase ASCII alphanumeric")
    lower, upper = _utc_bound(start), _utc_bound(end)
    if lower >= upper:
        raise ValueError("start must be earlier than end")
    columns = ["calc_time", "funding_interval_hours", "last_funding_rate"]
    selected = _verified_paths(Path(root), symbol, lower, upper, "fundingRate")
    records = [
        record for path in selected for record in _read_funding_csvs(path, lower, upper)
    ]
    frame = pd.DataFrame.from_records(records, columns=columns)
    if frame.empty:
        frame["calc_time"] = pd.Series(dtype="datetime64[ns, UTC]")
        frame["funding_interval_hours"] = pd.Series(dtype="int64")
        return frame
    frame = frame.drop_duplicates(subset=["calc_time"], keep="last").sort_values(
        "calc_time"
    )
    frame = frame.reset_index(drop=True)
    frame["calc_time"] = pd.to_datetime(frame["calc_time"], utc=True)
    frame["funding_interval_hours"] = frame["funding_interval_hours"].astype("int64")
    return frame
