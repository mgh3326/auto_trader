"""Pre-registered constants for hk 7300 (US earnings gap-hold, first test).

Every value here is pinned by `research/experiments/manifests/hk-7300-us-earnings-gap.json`.
A test (`tests/research/us_earnings_gap/test_manifest_pins.py`) fails if the
manifest and this module disagree. Changing a value here is a new manifest
version, not an edit.

Research only: no broker, database, scheduler or order path is imported here.
"""

from __future__ import annotations

from datetime import date, time
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")

CORPUS_ID = "us-intraday-corpus-v1"
FREQUENCY = "1m"

# Exploration window (the corpus's own 2016-01..2024-12 exploration partition).
# The sealed holdout starts 2025-01-01 and is never read by this package.
EXPLORATION_START = date(2016, 1, 1)
EXPLORATION_END = date(2024, 12, 31)
HOLDOUT_START = date(2025, 1, 1)

# Regular session, America/New_York. The session end is the XNYS close from
# exchange_calendars: 16:00 on ordinary days and 13:00 on early-close days. Bars
# at or after the session end are extended hours and are never read as the exit.
REGULAR_OPEN = time(9, 30)
REGULAR_CLOSE = time(16, 0)
EXCHANGE_CALENDAR = "XNYS"
# A last regular bar counts as "the close" when it starts within this many minutes
# of the session end (the exchange-calendar close).
CLOSE_TOLERANCE_MINUTES = 5

# A day is a calendar session when at least this many symbols have a 09:30 bar.
CALENDAR_MIN_SYMBOLS = 20

# Known-at rules (Benzinga gives a date and a time-of-day class, not a timestamp).
# bmo: released before the open -> known 07:00 ET on the event date.
# amc: released after the close  -> known 16:05 ET on the event date.
# dmh and blank/unknown time classes are excluded (intraday or unknown release).
BMO_KNOWN_AT = time(7, 0)
AMC_KNOWN_AT = time(16, 5)

# Pre-registered stopping thresholds (manifest stopping_rules, version 2).
# The primary claim is made only when B_price_event_sec has at least this many
# measured trades at the primary theta, and when no provider's unmeasured share
# exceeds the second threshold. Otherwise the study reports no alpha claim.
MIN_PRIMARY_TRADES = 100
MAX_UNMEASURED_SHARE = 0.10
# Only this reason counts as a missing-bar exclusion in the coverage denominator.
MISSING_BAR_REASON = "session_not_measured"

# Price-only gap threshold |open/prev_close - 1| >= theta. Primary theta is fixed
# before reading; the two sensitivities are reported and counted in the budget.
THETA_PRIMARY = 0.03
THETA_SENSITIVITY = (0.02, 0.05)

# Round-trip cost in basis points (deducted once per trade, equal capital per trade).
COSTS_ROUND_TRIP_BP = (0, 10, 25)
PRIMARY_COST_BP = 10
DELTA_MIN_PER_TRADE = 0.0010  # 10 bp of net return per trade

ALPHA = 0.05
BOOTSTRAP_SEED = 20261129

# SEC EDGAR 8-K item 2.02 (Results of Operations and Financial Condition).
SEC_FORM = "8-K"
SEC_ITEM = "2.02"
# A Benzinga row and an SEC filing describe the same event when their ET dates
# differ by at most this many days.
MATCH_DAY_TOLERANCE = 1
