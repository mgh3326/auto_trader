"""Price data for hk 7339: yfinance adjusted closes, cached outside the repo.

Adjustment basis: ``yfinance.download(auto_adjust=True)`` Close, which is
adjusted for splits and dividends (an approximate total-return series). Raw
price files are written under ``--data-dir`` (default
``~/.cache/auto-trader-research/us-etf-taa``), which must not be inside the
repository. A JSON sidecar records the fetch time, library versions, the
request, row counts and the file sha256.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd

from research.us_etf_taa.rules import ALL_TICKERS

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATA_DIR = Path("~/.cache/auto-trader-research/us-etf-taa").expanduser()

SPEC = {
    "provider": "yfinance",
    "function": "download",
    "field": "Close",
    "auto_adjust": True,
    "interval": "1d",
    "tickers": sorted(ALL_TICKERS),
}


def spec_sha256() -> str:
    """Hash of the data request, pinned in the manifest."""
    blob = json.dumps(SPEC, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()


def resolve_data_dir(path: Path) -> Path:
    resolved = path.expanduser().resolve()
    if resolved == REPO_ROOT or REPO_ROOT in resolved.parents:
        raise ValueError("data dir must be outside the repository")
    return resolved


def fetch(start: str, end_exclusive: str) -> pd.DataFrame:
    """Download adjusted closes; columns are tickers, index is session dates."""
    import yfinance as yf

    raw = yf.download(
        list(SPEC["tickers"]),
        start=start,
        end=end_exclusive,
        auto_adjust=True,
        progress=False,
        group_by="column",
        threads=False,
    )
    close = raw["Close"][list(SPEC["tickers"])]
    close.index = pd.DatetimeIndex(close.index).tz_localize(None)
    close.index.name = "Date"
    return close.sort_index()


def write_cache(frame: pd.DataFrame, data_dir: Path, label: str, request: dict) -> Path:
    """Write the price CSV and its sidecar; the file is never overwritten silently."""
    data_dir.mkdir(parents=True, exist_ok=True)
    csv_path = data_dir / f"prices-{label}.csv"
    if csv_path.exists():
        raise FileExistsError(f"{csv_path} exists; choose a new label")
    frame.to_csv(csv_path, float_format="%.10g")
    digest = hashlib.sha256(csv_path.read_bytes()).hexdigest()
    meta = {
        "label": label,
        "fetched_at_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "request": request,
        "spec": SPEC,
        "spec_sha256": spec_sha256(),
        "yfinance_version": _version("yfinance"),
        "pandas_version": pd.__version__,
        "csv": csv_path.name,
        "csv_sha256": digest,
        "rows": int(frame.dropna(how="all").shape[0]),
        "first_date": str(frame.dropna(how="all").index[0].date()),
        "last_date": str(frame.dropna(how="all").index[-1].date()),
        "non_missing_by_ticker": {
            t: int(frame[t].notna().sum()) for t in frame.columns
        },
    }
    (data_dir / f"prices-{label}.meta.json").write_text(
        json.dumps(meta, indent=2, sort_keys=True) + "\n"
    )
    return csv_path


def load_cache(data_dir: Path, label: str) -> tuple[pd.DataFrame, dict]:
    """Load a cached price file after checking its sha256 against the sidecar."""
    meta_path = data_dir / f"prices-{label}.meta.json"
    meta = json.loads(meta_path.read_text())
    csv_path = data_dir / meta["csv"]
    digest = hashlib.sha256(csv_path.read_bytes()).hexdigest()
    if digest != meta["csv_sha256"]:
        raise ValueError(f"{csv_path.name} does not match its recorded sha256")
    if meta["spec_sha256"] != spec_sha256():
        raise ValueError("cached data was fetched with a different request spec")
    frame = pd.read_csv(csv_path, index_col=0, parse_dates=True)
    frame.index.name = "Date"
    return frame[list(SPEC["tickers"])], meta


def _version(name: str) -> str:
    from importlib.metadata import version

    return version(name)
