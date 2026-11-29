"""Extract the 09:30-10:00 ET 1-minute window from the Alpaca SIP corpus.

Reads ONLY ``dataset/freq=1m/market=us/year=2016..2024`` partitions. The guard
refuses the ``holdout/`` tree and any ``year>=2025`` partition outright — the
corpus holdout is sealed (hk 7262).

Output parquet columns: ``symbol``, ``session`` (ET calendar date of the bar),
``minute_et`` (570..600), ``o``, ``h``, ``l``, ``c``, ``v``. Prices and volume
are the corpus values verbatim (split-adjusted SIP bars; see the corpus
manifest).
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pandas as pd
import pyarrow.parquet as pq

# ET minutes since midnight for the ORB window 09:30..10:00 inclusive.
MIN_LO = 9 * 60 + 30
MIN_HI = 10 * 60
# UTC hours that can contain the window under EDT (UTC-4) or EST (UTC-5):
# EDT -> 13:30..14:00 UTC, EST -> 14:30..15:00 UTC.
UTC_HOURS = (13, 14, 15)
EXPECTED_YEARS = tuple(range(2016, 2025))
SEALED_YEAR = 2025

COLUMNS = ["symbol", "ts_utc", "session_date", "open", "high", "low", "close", "volume"]


def guard_year_dir(year_dir: Path) -> int:
    """Return the year for a ``year=YYYY`` partition, refusing sealed data."""
    if "holdout" in year_dir.parts:
        raise SystemExit(f"REFUSED: holdout path {year_dir}")
    name = year_dir.name
    if not (name.startswith("year=") and name[5:].isdigit()):
        raise SystemExit(f"REFUSED: not a year partition: {year_dir}")
    year = int(name[5:])
    if year >= SEALED_YEAR:
        raise SystemExit(f"REFUSED: sealed partition year={year} >= {SEALED_YEAR}")
    if year < EXPECTED_YEARS[0]:
        raise SystemExit(f"REFUSED: unexpected year={year}")
    return year


def extract_file(path: Path) -> pd.DataFrame:
    """Return the 09:30-10:00 ET window rows of one symbol-year parquet file."""
    table = pq.read_table(path, columns=COLUMNS)
    df = table.to_pandas()
    df = df[df["ts_utc"].dt.hour.isin(UTC_HOURS)]
    if df.empty:
        return df.iloc[0:0].assign(
            session=pd.Series(dtype="string"), minute_et=pd.Series(dtype="int16")
        )
    et = df["ts_utc"].dt.tz_convert("America/New_York")
    minute = et.dt.hour * 60 + et.dt.minute
    mask = (minute >= MIN_LO) & (minute <= MIN_HI)
    df = df.loc[mask].copy()
    if df.empty:
        return df
    df["session"] = et.loc[mask].dt.date.astype("string")
    df["minute_et"] = minute.loc[mask].astype("int16")
    return df[
        ["symbol", "session", "minute_et", "open", "high", "low", "close", "volume"]
    ].rename(
        columns={"open": "o", "high": "h", "low": "l", "close": "c", "volume": "v"}
    )


def extract_year(year_dir: Path, out_dir: Path) -> tuple[int, int]:
    """Extract one year partition; returns (files_read, window_rows_kept)."""
    guard_year_dir(year_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    files = sorted(year_dir.glob("part-*.parquet"))
    if not files:
        raise SystemExit(f"REFUSED: no parts in {year_dir}")
    kept = 0
    for i, path in enumerate(files):
        df = extract_file(path)
        if df.empty:
            continue
        df.to_parquet(out_dir / f"part-{i:05d}.parquet", index=False)
        kept += len(df)
    return len(files), kept


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m research.orb_rvol.extract",
        description="Extract the 09:30-10:00 ET window from the sealed-free corpus partitions.",
    )
    parser.add_argument(
        "--corpus", type=Path, required=True, help="corpus root (us-intraday-corpus-v1)"
    )
    parser.add_argument(
        "--out", type=Path, required=True, help="output dir for window parquets"
    )
    args = parser.parse_args(argv)

    dataset = args.corpus / "dataset" / "freq=1m" / "market=us"
    year_dirs = {d.name: d for d in dataset.iterdir() if d.is_dir()}
    for d in year_dirs.values():
        guard_year_dir(d)  # refuses holdout tree and year>=2025 before any read
    present = sorted(int(n[5:]) for n in year_dirs)
    if present != list(EXPECTED_YEARS):
        raise SystemExit(
            f"REFUSED: expected year partitions {EXPECTED_YEARS}, found {tuple(present)}"
        )

    for year in EXPECTED_YEARS:
        files, kept = extract_year(dataset / f"year={year}", args.out / f"year={year}")
        print(f"year={year}: {files} files -> {kept} window rows", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
