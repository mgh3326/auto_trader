"""Fixed constants of the KR disclosure-HOLD v2 study on daily bars (hk 7355).

Manifest v2 of hypothesis ``H-7299-kr-disclosure-hold``. The pre-registration text is
``PREREG_V2.md``; every value here is pinned by it and by the manifest. Changing one
is a new manifest version, never a re-run. ``tests/research/kr_disclosure_hold`` asserts
these literals so an edit cannot pass silently.

v1 (``spec.py``, intraday 09:00–09:15 bars) is kept beside this module unchanged.
"""

from __future__ import annotations

from datetime import time
from decimal import Decimal
from zoneinfo import ZoneInfo

from research.kr_disclosure_hold.spec import HYPOTHESIS_ID

SPEC_ID_V2 = "kr-disclosure-hold-v2-daily"
MANIFEST_RELPATH_V2 = "research/experiments/manifests/h-7299-kr-disclosure-hold-v2.json"
PREREG_V2_RELPATH = "research/kr_disclosure_hold/PREREG_V2.md"
REGISTRY_RELPATH = "research/experiments/registry.json"
HYPOTHESIS = HYPOTHESIS_ID

KST = ZoneInfo("Asia/Seoul")
MARKET = "kr"
CALENDAR = "XKRX"
VENUE = "KRX"
BAR_TABLE = "public.kr_candles_1d"

# Decision instant: the KRX regular open of the decision session (09:00 KST).
DECISION_TIME = time(9, 0)

# Candidate generator, from the bar of the session before the decision session (D-1).
TOP_N = 20
BREAKOUT_LOOKBACK_SESSIONS = 20  # close(D-1) strictly above the 20 closes before D-1

# Hold rule: dilution disclosures whose event date falls in the HOLD_SESSIONS trading
# sessions immediately before D (D-5..D-1). The decision session itself is excluded.
HOLD_SESSIONS = 5

# Holding periods, in XKRX sessions after the decision session D. Exit is the close of
# session D+h; h = 0 is the close of D itself.
HORIZONS_SESSIONS = (0, 4)
PRIMARY_HORIZON = 4  # reported first; each horizon is its own verdict

# Round-trip cost as a fraction of notional: 0, 20 and 40 bp. The verdict is judged at
# PRIMARY_COST only (the ROB-1054/1055 cost table); the other two are sensitivity.
COST_LEVELS = (Decimal("0"), Decimal("0.002"), Decimal("0.004"))
PRIMARY_COST = Decimal("0.004")

# Verdict thresholds (pre-registered, same as v1).
MIN_FILLED_TRADES = 30
MIN_SKIPPED_TRADES = 10
MAX_UNKNOWN_SHARE = Decimal("0.20")

# Windows (pre-registered). Design: mechanics and sample planning, no verdict.
# Test: sealed; the first look on this manifest version.
DESIGN_WINDOW = ("2026-01-19", "2026-06-30")
TEST_WINDOW = ("2026-07-01", "2026-11-27")
# DART dilution rows are first ingested on this date (earlier decisions are not covered).
FIRST_COLLECTED_DAY = "2026-01-19"

# Dilution disclosure kinds: report-name prefixes, matched after whitespace and [...] tags.
DILUTION_PREFIXES = (
    ("rights_issue", "유상증자결정"),
    ("convertible_bond", "전환사채권발행결정"),
    ("bond_with_warrant", "신주인수권부사채권발행결정"),
)

LEG_BREAKOUT = "breakout"
LEG_PULLBACK = "pullback"
LEGS = (LEG_BREAKOUT, LEG_PULLBACK)

ARM_A = "A_price_only"
ARM_B = "B_price_plus_hold"
ARM_C = "C_matched_price_filter"
ARMS = (ARM_A, ARM_B, ARM_C)

# Hold states (precedence: held > unknown_time > late_ingest > no_disclosure).
# A decision whose hold window is not fully collected is not a candidate at all
# (state NOT_COVERED, counted, excluded from every arm).
STATE_HELD = "held"
STATE_UNKNOWN_TIME = "unknown_time"
STATE_LATE_INGEST = "late_ingest"
STATE_NONE = "no_disclosure"
STATE_NOT_COVERED = "not_collected"
UNKNOWN_STATES = frozenset({STATE_UNKNOWN_TIME})

# Fill states.
FILL_OK = "filled"
FILL_NO_ENTRY_BAR = "no_entry_bar"
FILL_NO_EXIT_BAR = "no_exit_bar"
