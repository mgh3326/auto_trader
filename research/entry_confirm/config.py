"""Frozen constants of ``entry-confirm-v1`` (hk 8853).

Everything the entry rules read is here. The experiment manifest pins the sha256
of this file; ``constants_line()`` is the one text the manifest carries, so a
changed number cannot go unnoticed. Legs, levels, bars, symbols and windows are
*imported* from the frozen hk 8846 package (``research.fib_reaction``) and are
not redefined; the manifest pins that package's files too.
"""

from __future__ import annotations

from research.fib_reaction import config as FC

RULE_VERSION = "entry-confirm-v1"

# --- inherited from hk 8846 (same legs, same levels, same bars) -----------------
SYMBOLS = FC.SYMBOLS
TIMEFRAMES = FC.TIMEFRAMES
FIB = FC.FIB
CONTROL = FC.CONTROL
SETS = ("F", "C")  # Fibonacci ratios, non-Fibonacci control ratios
LEVEL_WINDOW_BARS = FC.LEVEL_WINDOW_BARS  # W = 24: bars after the leg is known
WARMUP_DAYS = FC.WARMUP_DAYS
EXPLORE_START = FC.EXPLORE_START
EXPLORE_END = FC.EXPLORE_END
DESIGN_END = FC.DESIGN_END
TEST_START = FC.TEST_START
TEST_END = FC.TEST_END

# --- the two entry arms ---------------------------------------------------------
HOLD_AFTER_WINDOW_BARS = 12  # an open trade is closed at the close of conf + W + 12
EXPIRY_BARS = LEVEL_WINDOW_BARS + HOLD_AFTER_WINDOW_BARS  # 36, absolute, both arms
T_STOP_ATR = 1.0  # arm T: stop = level -/+ k x ATR, k = 1
K_STOP_PAD_ATR = 0.1  # arm K: stop = the confirm bar's extreme -/+ 0.1 x ATR
TARGETS_R = (1.0, 2.0)  # two reports: 1R and 2R
FEE_PER_SIDE = 0.001  # 0.1 % of the traded price on entry and again on exit
ARMS = ("Tc", "To", "K")  # T conservative, T optimistic, K
# Tc: no target is allowed on the bar that fills the limit (the order of the touch
# and the high inside that bar is unknown); To: it is. K enters at the next open.

# --- inference --------------------------------------------------------------
BOOTSTRAP_SEED = 8853
BOOTSTRAP_DRAWS = 2000
ALPHA = 0.05 / 2  # two timeframes, Bonferroni, percentile interval as in hk 8846
EQUIVALENCE_MARGIN_R = 0.05  # expectancy per signal, in R
MIN_CLUSTERS = 300  # legs per timeframe in the test window


def _fmt(value: float) -> str:
    text = repr(float(value))
    return text[:-2] if text.endswith(".0") else text


def constants_pairs() -> list[tuple[str, str]]:
    return [
        ("SYMBOLS", ",".join(SYMBOLS)),
        ("TIMEFRAMES", ",".join(f"{k}={v}" for k, v in TIMEFRAMES.items())),
        ("FIB", ",".join(_fmt(r) for r in FIB)),
        ("CONTROL", ",".join(_fmt(r) for r in CONTROL)),
        ("LEVEL_WINDOW_BARS", str(LEVEL_WINDOW_BARS)),
        ("HOLD_AFTER_WINDOW_BARS", str(HOLD_AFTER_WINDOW_BARS)),
        ("EXPIRY_BARS", str(EXPIRY_BARS)),
        ("T_STOP_ATR", _fmt(T_STOP_ATR)),
        ("K_STOP_PAD_ATR", _fmt(K_STOP_PAD_ATR)),
        ("K_ENTRY", "next_bar_open"),
        ("TARGETS_R", ",".join(_fmt(m) for m in TARGETS_R)),
        ("FEE_PER_SIDE", _fmt(FEE_PER_SIDE)),
        ("LEVEL", "exact_level_no_band"),
        ("EXPLORE", f"{EXPLORE_START}..{EXPLORE_END}"),
        ("DESIGN_END", DESIGN_END),
        ("TEST", f"{TEST_START}..{TEST_END}"),
        ("WARMUP_DAYS", str(WARMUP_DAYS)),
        ("BOOTSTRAP_SEED", str(BOOTSTRAP_SEED)),
        ("BOOTSTRAP_DRAWS", str(BOOTSTRAP_DRAWS)),
        ("ALPHA", _fmt(ALPHA)),
        ("EQUIVALENCE_MARGIN_R", _fmt(EQUIVALENCE_MARGIN_R)),
        ("MIN_CLUSTERS", str(MIN_CLUSTERS)),
    ]


def constants_line() -> str:
    return " ".join(f"{k}={v}" for k, v in constants_pairs())
