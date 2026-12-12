"""Frozen constants of ``fib-reaction-v1`` (hk 8846).

Everything the rules read is here and nowhere else. The experiment manifest pins
the sha256 of this file; ``constants_line()`` is the single text the manifest
carries, so a changed number cannot go unnoticed. Distances are in multiples of
the leg's ATR(14) taken at the confirmation bar, never in percent.
"""

from __future__ import annotations

RULE_VERSION = "fib-reaction-v1"

SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "BNBUSDT", "DOGEUSDT")
TIMEFRAMES = {"1h": 60, "4h": 240}  # name -> minutes, UTC-aligned closed bars

# --- legs -------------------------------------------------------------------
PIVOT_K = 2  # left = right = 2 bars, strict (same rule as AT retro pivot_levels)
ATR_PERIOD = 14  # Wilder
LEG_MIN_ATR = 4.0  # N: a leg is at least N x ATR(14 at the end pivot's confirmation)

# --- events -----------------------------------------------------------------
BAND_ATR = 0.1  # b: the level band is level +- b x ATR
REACT_ATR = 1.0  # R: reaction / break distance from the level, in ATR
HORIZON_BARS = 12  # H: bars after the entry bar in which the outcome is judged
LEVEL_WINDOW_BARS = 24  # W: bars after confirmation in which a level can be entered

# --- arms -------------------------------------------------------------------
FIB = (0.382, 0.5, 0.618, 0.786, 0.886)
CONTROL = (0.33, 0.45, 0.55, 0.70, 0.83)
PLACEBO_LOW = 0.3
PLACEBO_HIGH = 0.9
PLACEBO_N = 5  # placebo ratios drawn per leg
PLACEBO_SEED = 8846
ARMS = ("F", "C", "P")

# --- windows (UTC, end exclusive) ----------------------------------------------
EXPLORE_START = "2021-01-01"
EXPLORE_END = "2024-01-01"
DESIGN_END = "2022-07-01"  # exploration is reported in two halves for replication
TEST_START = "2024-04-01"
TEST_END = "2026-07-01"
WARMUP_DAYS = 30  # bars before a window start are read only for ATR and pivot state

# --- inference --------------------------------------------------------------
BOOTSTRAP_SEED = 8846
BOOTSTRAP_DRAWS = 2000
ALPHA = 0.05 / 2  # family = the two timeframes, Bonferroni, two-sided
EQUIVALENCE_MARGIN = 0.02  # reaction-rate points
MIN_CLUSTERS = 300  # legs per timeframe in the test window


def _fmt(value: float) -> str:
    text = repr(float(value))
    return text[:-2] if text.endswith(".0") else text


def constants_pairs() -> list[tuple[str, str]]:
    """Name/value pairs in a fixed order; the manifest carries these."""

    return [
        ("SYMBOLS", ",".join(SYMBOLS)),
        ("TIMEFRAMES", ",".join(f"{k}={v}" for k, v in TIMEFRAMES.items())),
        ("PIVOT_K", str(PIVOT_K)),
        ("ATR_PERIOD", str(ATR_PERIOD)),
        ("LEG_MIN_ATR", _fmt(LEG_MIN_ATR)),
        ("BAND_ATR", _fmt(BAND_ATR)),
        ("REACT_ATR", _fmt(REACT_ATR)),
        ("HORIZON_BARS", str(HORIZON_BARS)),
        ("LEVEL_WINDOW_BARS", str(LEVEL_WINDOW_BARS)),
        ("FIB", ",".join(_fmt(r) for r in FIB)),
        ("CONTROL", ",".join(_fmt(r) for r in CONTROL)),
        ("PLACEBO", f"U[{_fmt(PLACEBO_LOW)},{_fmt(PLACEBO_HIGH)}]x{PLACEBO_N}"),
        ("PLACEBO_SEED", str(PLACEBO_SEED)),
        ("EXPLORE", f"{EXPLORE_START}..{EXPLORE_END}"),
        ("DESIGN_END", DESIGN_END),
        ("TEST", f"{TEST_START}..{TEST_END}"),
        ("WARMUP_DAYS", str(WARMUP_DAYS)),
        ("BOOTSTRAP_SEED", str(BOOTSTRAP_SEED)),
        ("BOOTSTRAP_DRAWS", str(BOOTSTRAP_DRAWS)),
        ("ALPHA", _fmt(ALPHA)),
        ("EQUIVALENCE_MARGIN", _fmt(EQUIVALENCE_MARGIN)),
        ("MIN_CLUSTERS", str(MIN_CLUSTERS)),
    ]


def constants_line() -> str:
    return " ".join(f"{k}={v}" for k, v in constants_pairs())
