"""Fixed constants of the KR disclosure-HOLD first round (hk 7299).

Every value here is pinned by ``PREREG.md`` and the manifest. Changing one is a new
manifest version, never a re-run. ``tests/research/kr_disclosure_hold`` asserts
these literals so an edit cannot pass silently.
"""

from __future__ import annotations

from datetime import time
from decimal import Decimal
from zoneinfo import ZoneInfo

SPEC_ID = "kr-disclosure-hold-v1"
HYPOTHESIS_ID = "H-7299-kr-disclosure-hold"
MANIFEST_RELPATH = "research/experiments/manifests/h-7299-kr-disclosure-hold.json"
REGISTRY_RELPATH = "research/experiments/registry.json"

KST = ZoneInfo("Asia/Seoul")
MARKET = "kr"
CALENDAR = "XKRX"
VENUE = "KRX"
SESSION_SEGMENT = "KRX_REGULAR"

# Candidate generator: 15 one-minute bars from 09:00 KST, decision at 09:15 KST.
OPEN_TIME = time(9, 0)
DECISION_TIME = time(9, 15)
FEATURE_BAR_COUNT = 15
BREAKOUT_BAR_COUNT = 5
TOP_N = 20

# Fills and cost: entry bar 09:15 (high), exit bar 15:19 on the next session (low).
ENTRY_BAR_START = time(9, 15)
EXIT_BAR_START = time(15, 19)
ROUND_TRIP_COST = Decimal("0.004")

# Hold window: the prior HOLD_SESSIONS trading sessions plus the decision session.
HOLD_SESSIONS = 5

# Verdict thresholds (pre-registered).
MIN_FILLED_TRADES = 30
MIN_SKIPPED_TRADES = 10
MAX_UNKNOWN_SHARE = Decimal("0.20")

# Windows (pre-registered). The design window carries no verdict.
DESIGN_WINDOW = ("2026-01-02", "2026-06-30")
DESIGN_VALIDATE_WINDOW = ("2026-07-01", "2026-09-30")
TEST_WINDOW = ("2026-10-01", "2026-11-27")

LEG_BREAKOUT = "breakout"
LEG_PULLBACK = "pullback"
LEGS = (LEG_BREAKOUT, LEG_PULLBACK)

ARM_A = "A_price_only"
ARM_B = "B_price_plus_hold"
ARM_C = "C_matched_price_filter"
ARMS = (ARM_A, ARM_B, ARM_C)

# Dilution disclosure kinds: (name, report-name prefix after whitespace and tags are removed).
DILUTION_PREFIXES = (
    ("rights_issue", "유상증자결정"),
    ("convertible_bond", "전환사채권발행결정"),
    ("bond_with_warrant", "신주인수권부사채권발행결정"),
)
MAJOR_REPORT_PREFIX = "주요사항보고서("

# Hold states (precedence: held > unknown_time > not_yet_collected > late_ingest > no_disclosure).
STATE_HELD = "held"
STATE_UNKNOWN_TIME = "unknown_time"
STATE_NOT_COLLECTED = "not_yet_collected"
STATE_LATE_INGEST = "late_ingest"
STATE_NONE = "no_disclosure"
UNKNOWN_STATES = frozenset({STATE_UNKNOWN_TIME, STATE_NOT_COLLECTED})

# Fill states.
FILL_OK = "filled"
FILL_NO_ENTRY_BAR = "no_entry_bar"
FILL_NO_EXIT_BAR = "no_exit_bar"
FILL_NO_FEATURES = "incomplete_opening_window"
