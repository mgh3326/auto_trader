"""Extract the 09:30-10:00 ET 1-minute window from the Alpaca SIP corpus.

Reads ONLY ``dataset/freq=1m/market=us/year=2016..2024`` partitions. The guard
refuses the ``holdout/`` tree and any ``year>=2025`` partition outright — the
corpus holdout is sealed (hk 7262). Directory names alone are not trusted:
every file is resolved (symlinks followed) and must stay inside the allowed
root with no ``holdout`` or ``year>=2025`` component and exactly one link,
so an aliased part file cannot smuggle sealed data into the outputs.

Outputs under ``--out`` (window) and ``--out``'s sibling ``roster/``:

- ``year=YYYY/part-*.parquet`` window rows: ``symbol``, ``session`` (ET
  calendar date of the bar), ``minute_et`` (570..600), ``o``, ``h``, ``l``,
  ``c``, ``v``.
- ``roster/year=YYYY.parquet`` expected-session roster: ``symbol``,
  ``session`` for every session on which the symbol has at least one 1m bar
  anywhere in the day — the eligibility set used to mark fully-absent
  symbol-days incomplete instead of dropping them silently.

Prices and volume are the corpus values verbatim (split-adjusted SIP bars;
see the corpus manifest). Output parquets carry the corpus schema metadata
(``SURVIVORSHIP_BIASED`` etc.) forward so standalone readers see the bias
label.
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path

import pandas as pd
import pyarrow as pa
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
ROSTER_COLUMNS = ["symbol", "session_date"]

# Extra keys stamped on every artifact this package writes, on top of the
# corpus files' own schema metadata (SURVIVORSHIP_BIASED, corpus_id, ...).
ARTIFACT_EXTRA_METADATA = {
    "hk_task": "7262",
    "artifact_purpose": "EXPLORATORY_BACKTEST_RESEARCH_ONLY",
}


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


def _check_resolved_parts(resolved: Path) -> None:
    """Refuse holdout trees and sealed year partitions in a canonical path."""
    if "holdout" in resolved.parts:
        raise SystemExit(f"REFUSED: holdout path {resolved}")
    for part in resolved.parts:
        if part.startswith("year=") and part[5:].isdigit():
            year = int(part[5:])
            if year >= SEALED_YEAR:
                raise SystemExit(
                    f"REFUSED: sealed partition year={year} >= {SEALED_YEAR} ({resolved})"
                )


def guard_parquet_file(path: Path, allowed_root: Path) -> Path:
    """Return the canonical path of ``path`` after sealed-data checks.

    Directory-name guards alone are insufficient: a ``part-*.parquet`` entry
    inside an allowed year directory could be a symlink (or hardlink) into the
    sealed holdout tree. Resolve the path, require it to stay inside
    ``allowed_root``, refuse ``holdout``/``year>=2025`` components in the
    *resolved* path, and refuse multiply-linked files (corpus parts are
    written once, ``st_nlink == 1``).
    """
    resolved = path.resolve()
    _check_resolved_parts(resolved)
    root = allowed_root.resolve()
    if not resolved.is_relative_to(root):
        raise SystemExit(f"REFUSED: {path} resolves outside allowed root {root}")
    try:
        nlink = os.stat(resolved).st_nlink
    except OSError as exc:
        raise SystemExit(f"REFUSED: cannot stat {resolved}: {exc}") from exc
    if nlink != 1:
        raise SystemExit(f"REFUSED: multiply-linked file {resolved} (nlink={nlink})")
    return resolved


def write_tagged_parquet(
    df: pd.DataFrame, path: Path, base_metadata: dict[bytes, bytes] | None = None
) -> None:
    """Write ``df`` as parquet with corpus/bias metadata on the schema.

    ``base_metadata`` (typically the source corpus file's schema metadata) is
    preserved; ``ARTIFACT_EXTRA_METADATA`` is merged on top.
    """
    table = pa.Table.from_pandas(df, preserve_index=False)
    metadata = dict(base_metadata or {})
    for key, value in ARTIFACT_EXTRA_METADATA.items():
        metadata[key.encode()] = value.encode()
    table = table.replace_schema_metadata(metadata)
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(table, path)


def extract_file(
    path: Path, allowed_root: Path
) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    """Return (window_df, roster_df, source_schema_metadata) for one file."""
    resolved = guard_parquet_file(path, allowed_root)
    table = pq.read_table(resolved, columns=COLUMNS)
    src_meta = dict(table.schema.metadata or {})
    df = table.to_pandas()
    roster = (
        df[ROSTER_COLUMNS].drop_duplicates().rename(columns={"session_date": "session"})
    )
    df = df[df["ts_utc"].dt.hour.isin(UTC_HOURS)]
    et = df["ts_utc"].dt.tz_convert("America/New_York")
    minute = et.dt.hour * 60 + et.dt.minute
    mask = (minute >= MIN_LO) & (minute <= MIN_HI)
    df = df.loc[mask].copy()
    df["session"] = et.loc[mask].dt.date.astype("string")
    df["minute_et"] = minute.loc[mask].astype("int16")
    window = df[
        ["symbol", "session", "minute_et", "open", "high", "low", "close", "volume"]
    ].rename(
        columns={"open": "o", "high": "h", "low": "l", "close": "c", "volume": "v"}
    )
    return window, roster, src_meta


def extract_file_roster(path: Path, allowed_root: Path) -> tuple[pd.DataFrame, dict]:
    """Return ((symbol, session) roster, source schema metadata)."""
    resolved = guard_parquet_file(path, allowed_root)
    meta = dict(pq.read_schema(resolved).metadata or {})
    table = pq.read_table(resolved, columns=ROSTER_COLUMNS)
    roster = (
        table.to_pandas().drop_duplicates().rename(columns={"session_date": "session"})
    )
    return roster, meta


def extract_year(
    year_dir: Path,
    out_dir: Path,
    roster_path: Path,
    allowed_root: Path,
    roster_only: bool = False,
) -> tuple[int, int]:
    """Extract one year partition; returns (files_read, window_rows_kept).

    Always writes the expected-session roster to ``roster_path``. With
    ``roster_only`` the expensive window extraction is skipped (used to
    regenerate the roster without re-reading full bar history).
    """
    guard_year_dir(year_dir)
    year_dir = year_dir.resolve()
    guard_year_dir(year_dir)  # re-check the canonical path (dir may be a link)
    out_dir.mkdir(parents=True, exist_ok=True)
    files = sorted(year_dir.glob("part-*.parquet"))
    if not files:
        raise SystemExit(f"REFUSED: no parts in {year_dir}")
    kept = 0
    roster_frames: list[pd.DataFrame] = []
    src_meta: dict[bytes, bytes] = {}
    for i, path in enumerate(files):
        if roster_only:
            roster_df_i, meta_i = extract_file_roster(path, allowed_root)
            roster_frames.append(roster_df_i)
            src_meta = meta_i or src_meta
            continue
        df, roster, meta = extract_file(path, allowed_root)
        roster_frames.append(roster)
        src_meta = meta or src_meta
        if df.empty:
            continue
        write_tagged_parquet(df, out_dir / f"part-{i:05d}.parquet", src_meta)
        kept += len(df)
    if roster_frames:
        roster_df = pd.concat(roster_frames, ignore_index=True).drop_duplicates()
        write_tagged_parquet(roster_df, roster_path, src_meta)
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
    parser.add_argument(
        "--roster-only",
        action="store_true",
        help="emit only the expected-session roster (cheap two-column scan)",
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

    roster_dir = args.out.parent / "roster"
    for year in EXPECTED_YEARS:
        files, kept = extract_year(
            dataset / f"year={year}",
            args.out / f"year={year}",
            roster_dir / f"year={year}.parquet",
            allowed_root=dataset,
            roster_only=args.roster_only,
        )
        print(
            f"year={year}: {files} files -> {kept} window rows"
            + (" (roster only)" if args.roster_only else ""),
            flush=True,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
