"""Frozen constants of ``order-block-v1`` (hk 8862).

Everything the rules read is here and nowhere else. The experiment manifest pins
the sha256 of this file; ``constants_line()`` is the single text the manifest
carries, so a changed number cannot go unnoticed. Distances are price distances;
ATR(14) is only used to refuse degenerate boxes and in the channel window.
"""

from __future__ import annotations

RULE_VERSION = "ob-v1"

SYMBOLS = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT", "BNBUSDT", "DOGEUSDT")
TIMEFRAMES = {"1h": 60, "4h": 240}  # name -> minutes, UTC-aligned closed bars

# --- order block (rule ob-v1, 쉽알남 lessons 7-8; engulf judged by the close) -------
# Approximate Binance spot tick sizes, fixed here. tol = max(2 ticks, 0.05% of the
# bearish candle's close); 0.05% decides for every symbol except DOGE below ~0.04.
TICKS = {
    "BTCUSDT": 0.01,
    "ETHUSDT": 0.01,
    "SOLUSDT": 0.01,
    "XRPUSDT": 0.0001,
    "BNBUSDT": 0.01,
    "DOGEUSDT": 0.00001,
}
TOL_TICKS = 2
TOL_PCT = 0.0005
PIVOT_K = 2  # same strict 2/2 pivots as AT retro pivot_levels (hk 8830) and hk 8846
ATR_PERIOD = 14
CHANNEL_WINDOW_BARS = (
    200  # pivots of the last 200 bars feed channel-v1 (the board's window is unknown)
)

# --- trade (all arms) -----------------------------------------------------------
LADDER = (("top", 0.25), ("mid", 0.25), ("bottom", 0.5))  # in the trade's own direction
EXPIRY_BARS = (
    48  # bars after the engulfing bar; unfilled orders cancel, a position closes
)
T2_MULT = 2.0  # T2 = filled average + T2_MULT x (T1 - filled average)
FEE_PER_SIDE = 0.001  # of the traded price, on every fill and every exit
MIN_RISK_ATR = 0.1  # a box whose planned risk is under 0.1 ATR is not a candidate

# --- arms -----------------------------------------------------------------------
ARMS = ("E", "ES", "EC")  # each is compared with its matched control set

# --- windows (UTC, end exclusive) -------------------------------------------------
EXPLORE_START = "2021-01-01"
EXPLORE_END = "2024-01-01"
DESIGN_END = "2022-07-01"
TEST_START = "2024-04-01"
TEST_END = "2026-07-01"
WARMUP_DAYS = 30

# --- inference ----------------------------------------------------------------------
BOOTSTRAP_SEED = 8862
BOOTSTRAP_DRAWS = 2000
ALPHA = 0.05 / 2  # family = the two timeframes (E minus control), two-sided
EQUIVALENCE_MARGIN_R = 0.05
MIN_CANDIDATES = (
    300  # E candidates and control candidates per timeframe in the test window
)


def _fmt(value: float) -> str:
    text = repr(float(value))
    return text[:-2] if text.endswith(".0") else text


def constants_pairs() -> list[tuple[str, str]]:
    """Name/value pairs in a fixed order; the manifest carries these."""

    return [
        ("SYMBOLS", ",".join(SYMBOLS)),
        ("TIMEFRAMES", ",".join(f"{k}={v}" for k, v in TIMEFRAMES.items())),
        ("TICKS", ",".join(f"{k}={_fmt(v)}" for k, v in TICKS.items())),
        ("TOL", f"max({TOL_TICKS}ticks,{_fmt(TOL_PCT)}xclose)"),
        ("ENGULF", "close_only: bull close>bear open and bull open<=bear close+tol"),
        ("PIVOT_K", str(PIVOT_K)),
        ("ATR_PERIOD", str(ATR_PERIOD)),
        ("CHANNEL_WINDOW_BARS", str(CHANNEL_WINDOW_BARS)),
        ("LADDER", ",".join(f"{n}={_fmt(w)}" for n, w in LADDER)),
        ("EXPIRY_BARS", str(EXPIRY_BARS)),
        ("T2_MULT", _fmt(T2_MULT)),
        ("FEE_PER_SIDE", _fmt(FEE_PER_SIDE)),
        ("MIN_RISK_ATR", _fmt(MIN_RISK_ATR)),
        ("ARMS", ",".join(ARMS)),
        ("EXPLORE", f"{EXPLORE_START}..{EXPLORE_END}"),
        ("DESIGN_END", DESIGN_END),
        ("TEST", f"{TEST_START}..{TEST_END}"),
        ("WARMUP_DAYS", str(WARMUP_DAYS)),
        ("BOOTSTRAP_SEED", str(BOOTSTRAP_SEED)),
        ("BOOTSTRAP_DRAWS", str(BOOTSTRAP_DRAWS)),
        ("ALPHA", _fmt(ALPHA)),
        ("EQUIVALENCE_MARGIN_R", _fmt(EQUIVALENCE_MARGIN_R)),
        ("MIN_CANDIDATES", str(MIN_CANDIDATES)),
    ]


def constants_line() -> str:
    return " ".join(f"{k}={v}" for k, v in constants_pairs())
