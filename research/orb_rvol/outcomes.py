"""Per-(symbol, session) ORB outcomes from extracted 09:30-10:00 ET window bars.

Rule semantics mirror ``research.orb_replay.rules.evaluate_day`` for N in {1, 2}
(hk 7197, fixed): H = highest high of the 09:30-09:34 bars; the first bar
starting 09:35-09:58 whose close is strictly above H for N consecutive bars is
the signal; entry at the next bar's open (latest 09:59); exit at the 10:00 bar's
open. A day missing any of the 31 window bars, with a duplicated minute, or with
a non-positive price / high<low in those bars is ``incomplete``; a complete day
with no signal is ``no_trade``. Equivalence with ``orb_replay.rules`` is pinned
by ``tests/research/orb_rvol/test_outcomes.py``.

This module is vectorized (numpy) because the corpus panel is ~1.1M
symbol-days; it is not a drop-in for the Decimal engine and is not used for
order-path decisions.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

# Window layout: 31 one-minute bars, minute_et 570..600 -> column 0..30.
N_BARS = 31
MIN_BASE = 9 * 60 + 30  # 570
OPENING_COLS = slice(0, 5)  # 09:30..09:34
SIGNAL_COLS = slice(5, 29)  # 09:35..09:58
FIRST5_COLS = slice(0, 5)
EXIT_COL = 30  # 10:00
EARLY_EXIT_COL = 15  # 09:45 — the single exit variant run for hk 7262
# Under the early-stop variant a trade is only taken when its entry bar opens
# before the stop: entry_col <= EARLY_EXIT_COL - 1 (entry minute <= 09:44).
EARLY_MAX_ENTRY_COL = EARLY_EXIT_COL - 1
N_VALUES = (1, 2)

COSTS_BP = (0, 10, 25)

STATUS_TRADE = "trade"
STATUS_NO_TRADE = "no_trade"
STATUS_INCOMPLETE = "incomplete"

REASON_DUPLICATE = "duplicate_bars"
REASON_MISSING = "missing_bars"
REASON_INVALID = "invalid_price"


@dataclass(frozen=True)
class SymbolDayArrays:
    """Per-day 31-bar panel for one symbol, indexed by sorted session."""

    sessions: np.ndarray  # sorted unique session strings, shape (n_days,)
    counts: np.ndarray  # bar count per (day, minute), shape (n_days, 31)
    open_: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    volume: np.ndarray
    first5_ok: np.ndarray  # bool (n_days,)
    first5_vol: np.ndarray  # float64, NaN unless first5_ok


def build_symbol_arrays(df: pd.DataFrame) -> SymbolDayArrays:
    """Pivot one symbol's window bars into (day, minute) arrays.

    ``df`` must contain only window bars for a single symbol with columns
    ``session`` (str), ``minute_et`` (int), ``o/h/l/c`` (float), ``v`` (float).
    """
    sessions, day_codes = np.unique(df["session"].to_numpy(), return_inverse=True)
    n_days = len(sessions)
    minute_idx = df["minute_et"].to_numpy(dtype=np.int64) - MIN_BASE
    if minute_idx.size and (minute_idx.min() < 0 or minute_idx.max() >= N_BARS):
        raise ValueError("minute_et outside the 09:30-10:00 window")
    flat = day_codes * N_BARS + minute_idx

    counts = np.zeros(n_days * N_BARS, dtype=np.int16)
    np.add.at(counts, flat, 1)
    counts = counts.reshape(n_days, N_BARS)

    def fill(col: str) -> np.ndarray:
        arr = np.full(n_days * N_BARS, np.nan)
        arr[flat] = df[col].to_numpy(dtype=np.float64)
        return arr.reshape(n_days, N_BARS)

    open_ = fill("o")
    high = fill("h")
    low = fill("l")
    close = fill("c")
    volume = fill("v")

    present = counts > 0
    cell_invalid = present & (
        (open_ <= 0) | (high <= 0) | (low <= 0) | (close <= 0) | (high < low)
    )
    first5_present = (counts[:, FIRST5_COLS] == 1).all(axis=1)
    first5_valid = ~cell_invalid[:, FIRST5_COLS].any(axis=1)
    first5_ok = first5_present & first5_valid
    with np.errstate(invalid="ignore"):
        first5_vol = np.where(
            first5_ok, np.nansum(volume[:, FIRST5_COLS], axis=1), np.nan
        )

    return SymbolDayArrays(
        sessions=sessions,
        counts=counts,
        open_=open_,
        high=high,
        low=low,
        close=close,
        volume=volume,
        first5_ok=first5_ok,
        first5_vol=first5_vol,
    )


def _day_status(arrays: SymbolDayArrays) -> tuple[np.ndarray, np.ndarray]:
    """Return (status, reason) per day: incomplete reason precedence dup>missing>invalid."""
    n_days = len(arrays.sessions)
    status = np.full(n_days, STATUS_NO_TRADE, dtype=object)
    reason = np.full(n_days, "", dtype=object)
    dup = (arrays.counts > 1).any(axis=1)
    missing = (arrays.counts == 0).any(axis=1)
    present = arrays.counts > 0
    invalid = (
        present
        & (
            (arrays.open_ <= 0)
            | (arrays.high <= 0)
            | (arrays.low <= 0)
            | (arrays.close <= 0)
            | (arrays.high < arrays.low)
        )
    ).any(axis=1)
    for mask, code in (
        (dup, REASON_DUPLICATE),
        (~dup & missing, REASON_MISSING),
        (~dup & ~missing & invalid, REASON_INVALID),
    ):
        status[mask] = STATUS_INCOMPLETE
        reason[mask] = code
    return status, reason


def _signals(
    close: np.ndarray, opening_high: np.ndarray, n: int
) -> tuple[np.ndarray, np.ndarray]:
    """First signal column (0-based within the 31-bar window) per day, or -1."""
    above = close[:, SIGNAL_COLS] > opening_high[:, None]  # cols 5..28
    if n == 1:
        has = above.any(axis=1)
        first = above.argmax(axis=1)  # first True index, 0 if none
        return np.where(has, SIGNAL_COLS.start + first, -1), has
    if n == 2:
        consec = above[:, :-1] & above[:, 1:]  # signal at second bar of pair
        has = consec.any(axis=1)
        first = consec.argmax(axis=1)
        # consec[j] True -> closes above at signal cols j and j+1 -> signal col 5+j+1
        return np.where(has, SIGNAL_COLS.start + first + 1, -1), has
    raise ValueError(f"unsupported n={n}")


def symbol_outcomes(df: pd.DataFrame) -> pd.DataFrame:
    """Evaluate the ORB rule for every (symbol, session) in a window-bar frame.

    Returns one row per (symbol, session, n) with status/reason, trade prices
    and ``gross_bp``, plus ``first5_ok``/``first5_vol`` (identical across n).
    """
    required = {"symbol", "session", "minute_et", "o", "h", "l", "c", "v"}
    missing_cols = required - set(df.columns)
    if missing_cols:
        raise ValueError(f"missing columns: {sorted(missing_cols)}")
    frames: list[pd.DataFrame] = []
    for symbol, sym_df in df.groupby("symbol", sort=True):
        arrays = build_symbol_arrays(sym_df)
        status, reason = _day_status(arrays)
        complete = status != STATUS_INCOMPLETE
        n_days = len(arrays.sessions)

        opening_high = np.full(n_days, np.nan)
        signal_col = {n: np.full(n_days, -1, dtype=np.int64) for n in N_VALUES}
        if complete.any():
            idx = np.flatnonzero(complete)
            opening_high[idx] = arrays.high[idx][:, :5].max(axis=1)
            for n in N_VALUES:
                cols, _has = _signals(arrays.close[idx], opening_high[idx], n)
                signal_col[n][idx] = cols

        entry_col = {n: signal_col[n] + 1 for n in N_VALUES}
        exit_open = arrays.open_[:, EXIT_COL]
        early_exit_open = arrays.open_[:, EARLY_EXIT_COL]
        rows_per_n = []
        for n in N_VALUES:
            has_trade = complete & (signal_col[n] >= 0)
            trade_idx = np.flatnonzero(has_trade)
            entry_open = np.full(n_days, np.nan)
            entry_open[has_trade] = arrays.open_[trade_idx, entry_col[n][has_trade]]
            gross = np.full(n_days, np.nan)
            with np.errstate(divide="ignore", invalid="ignore"):
                gross[has_trade] = (
                    (exit_open[has_trade] - entry_open[has_trade])
                    / entry_open[has_trade]
                    * 10000.0
                )
            # Early-stop variant: exit at the 09:45 bar open; only entries
            # strictly before 09:45 qualify (late signals become no_trade).
            early_ok = has_trade & (entry_col[n] <= EARLY_MAX_ENTRY_COL)
            gross_early = np.full(n_days, np.nan)
            with np.errstate(divide="ignore", invalid="ignore"):
                gross_early[early_ok] = (
                    (early_exit_open[early_ok] - entry_open[early_ok])
                    / entry_open[early_ok]
                    * 10000.0
                )
            day_status = np.where(
                has_trade,
                STATUS_TRADE,
                np.where(complete, STATUS_NO_TRADE, STATUS_INCOMPLETE),
            )
            minute = signal_col[n] + MIN_BASE
            entry_minute = entry_col[n] + MIN_BASE
            rows_per_n.append(
                pd.DataFrame(
                    {
                        "symbol": symbol,
                        "session": arrays.sessions,
                        "n": n,
                        "status": day_status,
                        "reason": np.where(complete, "", reason),
                        "opening_high": opening_high,
                        "signal_minute_et": np.where(has_trade, minute, -1),
                        "entry_minute_et": np.where(has_trade, entry_minute, -1),
                        "entry_price": entry_open,
                        "exit_price": np.where(has_trade, exit_open, np.nan),
                        "gross_bp": gross,
                        "gross_bp_early": gross_early,
                        "first5_ok": arrays.first5_ok,
                        "first5_vol": arrays.first5_vol,
                    }
                )
            )
        frames.append(pd.concat(rows_per_n, ignore_index=True))
    if not frames:
        return pd.DataFrame(
            columns=[
                "symbol",
                "session",
                "n",
                "status",
                "reason",
                "opening_high",
                "signal_minute_et",
                "entry_minute_et",
                "entry_price",
                "exit_price",
                "gross_bp",
                "gross_bp_early",
                "first5_ok",
                "first5_vol",
            ]
        )
    return pd.concat(frames, ignore_index=True)


def add_expected_sessions(outcomes: pd.DataFrame, roster: pd.DataFrame) -> pd.DataFrame:
    """Add incomplete rows for expected (symbol, session) pairs with no window bars.

    ``roster`` is the expected-session set from ``extract`` (symbol, session
    for every session where the symbol has at least one 1m bar that day). A
    symbol-day absent from ``outcomes`` entirely — e.g. the stock traded but
    produced zero bars in 09:30-10:00 — is an expected session that must be
    scored ``incomplete``/``missing_bars`` rather than silently dropped, so
    incomplete-share statistics cover the full eligibility range.
    """
    required = {"symbol", "session"}
    for df, name in ((outcomes, "outcomes"), (roster, "roster")):
        missing_cols = required - set(df.columns)
        if missing_cols:
            raise ValueError(f"{name} missing columns: {sorted(missing_cols)}")
    observed = outcomes[["symbol", "session"]].drop_duplicates()
    expected = roster[["symbol", "session"]].drop_duplicates()
    merged = expected.merge(
        observed, on=["symbol", "session"], how="left", indicator=True
    )
    matched = int((merged["_merge"] == "both").sum())
    if len(expected) and matched == 0:
        raise ValueError(
            "no roster (symbol, session) pairs matched outcomes — "
            "session label mismatch between roster and window extraction?"
        )
    absent = merged.loc[merged["_merge"] == "left_only", ["symbol", "session"]]
    if absent.empty:
        return outcomes
    # Absent sessions may be legitimately new dates (e.g. a market-wide window
    # gap), but they must still be ISO dates — anything else is a label bug.
    bad = absent.loc[~absent["session"].astype(str).str.match(r"^\d{4}-\d{2}-\d{2}$")]
    if len(bad):
        raise ValueError(
            f"roster sessions with non-ISO labels: {len(bad)} rows "
            f"(e.g. {bad.iloc[0].tolist()})"
        )
    rows = []
    for n in N_VALUES:
        rows.append(
            absent.assign(
                n=n,
                status=STATUS_INCOMPLETE,
                reason=REASON_MISSING,
                opening_high=np.nan,
                signal_minute_et=-1,
                entry_minute_et=-1,
                entry_price=np.nan,
                exit_price=np.nan,
                gross_bp=np.nan,
                gross_bp_early=np.nan,
                first5_ok=False,
                first5_vol=np.nan,
            )
        )
    return pd.concat([outcomes, *rows], ignore_index=True)
