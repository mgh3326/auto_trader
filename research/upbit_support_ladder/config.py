"""Frozen constants of ``upbit-support-ladder-v1`` (hk 8590).

Everything the rules read is here and nowhere else. The experiment manifest
pins the sha256 of this file; ``constants_line()`` is the single text that the
manifest and the Pine mirrors carry, so a changed number cannot go unnoticed.
Distances are in multiples of ``ATR_BASE`` (the median 15-minute ATR(14) of the
previous 7 days), never in percent.
"""

from __future__ import annotations

RULE_VERSION = "upbit-support-ladder-v1"

MARKETS = ("KRW-BTC", "KRW-ETH", "KRW-SOL", "KRW-XRP", "KRW-LINK")

# --- bars -----------------------------------------------------------------
SIGNAL_MINUTES = 15
SLOTS_PER_DAY = 96
ATR_PERIOD = 14
ATR_BASE_LOOKBACK = 672  # 7 days of 15-minute slots
ATR_BASE_MIN = 500

# --- event detection ---------------------------------------------------------
DROP_LOOKBACK = 96  # 24 h high
DROP_LOOKBACK_MIN = 90
D_TRIGGER = 15.0  # (H96 - close) / ATR_BASE at or above: a decline event
D_REARM = 8.0  # the coin is armed again once depth has fallen below this
RANGE_WINDOW = 192  # 48 h
RANGE_WINDOW_MIN = 170
RANGE_MAX = 30.0  # 48 h (high - low) / ATR_BASE at or below: a "range" context
LOCKOUT = 96  # slots after a trigger during which the coin triggers nothing
REDROP_WINDOW = 672  # a prior drop-family trigger within 7 days ...
REDROP_BOUNCE = 1 / 3  # ... and a bounce of this fraction of its depth in between

# --- supports -------------------------------------------------------------
SWING_K = 8  # a swing low is the lowest low of 8 slots either side
SUPPORT_LOOKBACK = 2880  # 30 days of 15-minute slots (counts only: 672 left 64 % of triggers without a support)
TOL = 2.0  # tolerance w = TOL * ATR_BASE (half-width of a support band)
SEP = 2.0  # supports at least SEP * w apart
N_MAX = 3
WEIGHTS = {1: (1.0,), 2: (1 / 3, 2 / 3), 3: (0.2, 0.4, 0.4)}

# --- release rules (arms b and d) ---------------------------------------------
REC_BOUNCE = 3.0  # recovery close at least this many ATR_BASE above the trough
PB_DEPTH = 2.0  # pullback of at least this many ATR_BASE before a re-entry

# --- horizons and costs ---------------------------------------------------------
H1_MINUTES = 60
H24_MINUTES = 1440
FEE = 0.0005  # Upbit KRW market, per side
SLIP_TAKER = 0.0010  # adverse, per side, on market-style executions only

# --- windows (UTC) ------------------------------------------------------------
DEV_START = "2025-07-25T00:00:00Z"
DEV_END = "2026-01-01T00:00:00Z"  # exclusive, trigger time
TEST_START = "2026-01-07T00:00:00Z"
TEST_END = "2026-12-03T15:00:00Z"  # exclusive, trigger time (24 h before the cut)
DATA_END = "2026-12-04T15:00:00Z"  # KST 2026-12-05 00:00, exclusive
CASE_START = "2026-12-04T15:00:00Z"  # KST 2026-12-05 00:00, the reproduction day
CASE_END = "2026-12-05T15:00:00Z"

BOOTSTRAP_SEED = 8590
BOOTSTRAP_DRAWS = 10000
MIN_CLUSTERS = 30


def _fmt(value: float) -> str:
    text = repr(float(value))
    return text[:-2] if text.endswith(".0") else text


def constants_pairs() -> list[tuple[str, str]]:
    """Name/value pairs in a fixed order; the manifest and Pine carry these."""

    return [
        ("ATR_PERIOD", str(ATR_PERIOD)),
        ("ATR_BASE_LOOKBACK", str(ATR_BASE_LOOKBACK)),
        ("DROP_LOOKBACK", str(DROP_LOOKBACK)),
        ("D_TRIGGER", _fmt(D_TRIGGER)),
        ("D_REARM", _fmt(D_REARM)),
        ("RANGE_WINDOW", str(RANGE_WINDOW)),
        ("RANGE_MAX", _fmt(RANGE_MAX)),
        ("LOCKOUT", str(LOCKOUT)),
        ("REDROP_WINDOW", str(REDROP_WINDOW)),
        ("REDROP_BOUNCE", "1/3"),
        ("SWING_K", str(SWING_K)),
        ("SUPPORT_LOOKBACK", str(SUPPORT_LOOKBACK)),
        ("TOL", _fmt(TOL)),
        ("SEP", _fmt(SEP)),
        ("N_MAX", str(N_MAX)),
        ("W1", "1"),
        ("W2", "1/3,2/3"),
        ("W3", "0.2,0.4,0.4"),
        ("REC_BOUNCE", _fmt(REC_BOUNCE)),
        ("PB_DEPTH", _fmt(PB_DEPTH)),
        ("H1_MINUTES", str(H1_MINUTES)),
        ("H24_MINUTES", str(H24_MINUTES)),
        ("FEE", _fmt(FEE)),
        ("SLIP_TAKER", _fmt(SLIP_TAKER)),
    ]


def constants_line() -> str:
    return " ".join(f"{k}={v}" for k, v in constants_pairs())
