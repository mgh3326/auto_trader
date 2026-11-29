"""RVOL computation and top-20 selection for the ORB exploration (hk 7262).

RVOL(s, d) = first-5-minute volume on day d / mean first-5-minute volume over
the prior LOOKBACK sessions (prior sessions only — no same-day or future
data). A symbol-day has a defined RVOL only when its first-5 bars are complete
(``first5_ok``) on d and on all LOOKBACK prior sessions, and the prior mean is
strictly positive; otherwise RVOL is NaN (the per-name filter treats that as
no-trade, the top-K selection treats it as ineligible).

``select_top_k`` picks the TOP_K eligible names per session by descending RVOL
(ties by symbol ascending) — the secondary universe-change comparison. The
primary fixed-basket comparison uses the same RVOL values as a per-name
threshold gate (trade only when RVOL >= threshold).

Parameters follow the operator scope refinement: 5-minute opening volume,
14-session lookback, top 20, thresholds 1.0 (primary) and 1.5 (sensitivity).
"""

from __future__ import annotations

import numpy as np
import pandas as pd

TOP_K = 20
LOOKBACK = 14
RVOL_PRIMARY = 1.0
RVOL_SENSITIVITY = 1.5


def build_panels(
    outcomes: pd.DataFrame,
) -> tuple[pd.Index, pd.Index, np.ndarray, np.ndarray]:
    """Return (symbols, sessions, first5_ok[bool SxD], first5_vol[float64 SxD]).

    ``outcomes`` must be rows for a single n with one row per present
    (symbol, session). Missing (symbol, session) cells stay False/NaN.
    """
    sub = outcomes[["symbol", "session", "first5_ok", "first5_vol"]]
    symbols = pd.Index(np.sort(sub["symbol"].unique()))
    sessions = pd.Index(np.sort(sub["session"].unique()))
    sym_pos = pd.Series(np.arange(len(symbols)), index=symbols)
    ses_pos = pd.Series(np.arange(len(sessions)), index=sessions)
    si = sub["symbol"].map(sym_pos).to_numpy()
    di = sub["session"].map(ses_pos).to_numpy()
    ok = np.zeros((len(symbols), len(sessions)), dtype=bool)
    vol = np.full((len(symbols), len(sessions)), np.nan, dtype=np.float64)
    ok[si, di] = sub["first5_ok"].to_numpy(dtype=bool)
    vol[si, di] = sub["first5_vol"].to_numpy(dtype=np.float64)
    return symbols, sessions, ok, vol


def compute_rvol(
    ok: np.ndarray, vol: np.ndarray, lookback: int = LOOKBACK
) -> np.ndarray:
    """RVOL matrix (S x D); NaN where undefined (insufficient history/volume)."""
    n_sym, n_day = ok.shape
    rvol = np.full((n_sym, n_day), np.nan, dtype=np.float64)
    if n_day <= lookback:
        return rvol
    for d in range(lookback, n_day):
        prior_ok = ok[:, d - lookback : d].all(axis=1)
        prior_mean = np.full(n_sym, np.nan)
        r = np.full(n_sym, np.nan)
        # prior_ok rows have first5_ok on all 14 priors -> finite volumes.
        if prior_ok.any():
            with np.errstate(invalid="ignore", divide="ignore"):
                prior_mean[prior_ok] = vol[prior_ok][:, d - lookback : d].mean(axis=1)
                r[prior_ok] = vol[prior_ok, d] / prior_mean[prior_ok]
        valid = ok[:, d] & prior_ok & np.isfinite(r) & (prior_mean > 0)
        rvol[valid, d] = r[valid]
    return rvol


def select_top_k(
    symbols: pd.Index,
    sessions: pd.Index,
    ok: np.ndarray,
    vol: np.ndarray,
    top_k: int = TOP_K,
    lookback: int = LOOKBACK,
) -> pd.DataFrame:
    """Select top_k symbols per session by RVOL; returns selection rows."""
    rvol = compute_rvol(ok, vol, lookback)
    rows: list[tuple[str, str, int, float]] = []
    for d in range(lookback, len(sessions)):
        cand = np.flatnonzero(np.isfinite(rvol[:, d]))
        if cand.size == 0:
            continue
        # Sort by (-rvol, symbol index) for determinism; symbols index sorted.
        order = cand[np.lexsort((cand, -rvol[cand, d]))][:top_k]
        for rank, s in enumerate(order, start=1):
            rows.append((symbols[s], sessions[d], rank, float(rvol[s, d])))
    return pd.DataFrame(rows, columns=["symbol", "session", "rank", "rvol"])


def rvol_gate_sessions(
    symbols: pd.Index,
    sessions: pd.Index,
    rvol: np.ndarray,
    threshold: float,
) -> dict[str, set]:
    """Per-symbol set of sessions where RVOL >= threshold (defined RVOL only)."""
    gate: dict[str, set] = {}
    for s in range(len(symbols)):
        days = np.flatnonzero(rvol[s] >= threshold)
        if days.size:
            gate[str(symbols[s])] = {str(sessions[d]) for d in days}
    return gate
