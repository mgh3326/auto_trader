"""Frozen literals of the run. Changing one is a new manifest version."""

from __future__ import annotations

from datetime import date

HYPOTHESIS_ID = "HK-8230-kr-swing-200d"
RULE_ID = "kr-swing-200d-v1"

# Signal rule (all on closes/highs through the signal session t).
BREAKOUT_LOOKBACK = 200  # highest high of the prior 200 sessions
MIN_PRIOR_HIGHS = 180  # >= 90% of the 200 prior highs must be known
SMA_SHORT, SMA_MID, SMA_LONG = 20, 60, 120
MIN_SMA_FRACTION = 0.9  # closes known in at least 90% of each SMA window
TV_WINDOW = 20
TV_MIN_KNOWN = 18  # traded value known on >= 18 of the 20 sessions
TV_FLOOR_KRW = 3_000_000_000.0
RS_LOOKBACK = 60  # relative strength = 60-session close return (group C)

# Entry and outcome scoring.
ENTRY_CAP = 1.03  # unfilled when next open > signal close * 1.03
ROUND_TRIP_COST = 0.0025  # 25 bp, applied once to every entered trade
TARGET = 0.10
STOP = 0.07
HORIZONS = (1, 5, 20)  # D+k = close of session t+k (entry session is D+1)
WINDOW = 20

# Splits (signal dates). Outcomes never read past their split's last session.
EXPLORATION_START = date(2015, 1, 1)
EXPLORATION_END = date(2022, 12, 31)
DIAGNOSTIC_START = date(2023, 1, 1)
DIAGNOSTIC_END = date(2024, 12, 31)
SPLITS: dict[str, tuple[date, date]] = {
    "exploration": (EXPLORATION_START, EXPLORATION_END),
    "diagnostic": (DIAGNOSTIC_START, DIAGNOSTIC_END),
}

SPLITS_ORDER = ("exploration", "diagnostic")
GROUPS = ("A", "B", "B_floor", "C")
GROUP_LABELS = {
    "A": "A rule (200d breakout + SMA20>60>120 + traded-value floor)",
    "B": "B breakout only (same dates, no alignment, no floor)",
    "B_floor": "B+ breakout + floor (no alignment) — extra",
    "C": "C same count/date by relative strength x traded value rank",
}
