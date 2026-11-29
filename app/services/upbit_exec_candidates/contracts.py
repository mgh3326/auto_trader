"""Fixed rules for the Upbit watch-vs-executable candidate snapshot (hk 7356).

Every number here is stamped into each stored snapshot (``params``), so a later
retro reads the rule the session saw. Changing a value is a new
``RULES_VERSION``. Nothing in this package places, previews or changes an order.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

RULES_VERSION = "hk7356-v1"

BENCHMARK_MARKET = "KRW-BTC"
QUOTE_CURRENCY = "KRW"

#: Relative-strength lookbacks, measured from one common anchor minute.
LOOKBACKS: tuple[tuple[str, timedelta], ...] = (
    ("1h", timedelta(hours=1)),
    ("24h", timedelta(hours=24)),
)
#: Traded value is summed over this window of stored one-minute bars.
VALUE_WINDOW = timedelta(hours=24)
#: The latest stored bar must start within this window ending at the anchor.
END_BAR_MAX_AGE = timedelta(minutes=10)
#: The start bar for a lookback is the latest bar at or before ``anchor - L``
#: and no older than this tolerance. Upbit stores no bar for a no-trade minute.
START_BAR_TOLERANCE = timedelta(minutes=30)

#: Book judgement thresholds (watch-vs-executable labels only; no order gate).
SPREAD_WIDE_BP = Decimal("25")
DEPTH_BANDS_BP: tuple[int, ...] = (10, 25)
DEPTH_JUDGE_BAND_BP = 25
DEPTH_THIN_KRW = Decimal("5000000")
#: Upbit's orderbook ``timestamp`` is the query time (docs, hk 6371). A book whose
#: exchange time differs from our receipt time by more than this is stale.
BOOK_MAX_SKEW = timedelta(seconds=5)

#: Upbit notice feed: the window read per snapshot, and how old the newest
#: received notice may be before the feed itself counts as unknown.
NOTICE_WINDOW = timedelta(days=30)
NOTICE_FEED_STALE_AFTER = timedelta(hours=48)

DEFAULT_LIMIT = 10
MAX_LIMIT = 30

# Closed reason vocabulary. ``book`` reasons come from the orderbook read at read
# time, ``event`` reasons from market_event and exchange notices.
REASON_SPREAD_WIDE = "spread_wide"
REASON_DEPTH_THIN = "depth_thin"
REASON_STALE_BOOK = "stale_book"
REASON_BOOK_UNAVAILABLE = "book_unavailable"
REASON_WARNING = "warning"
REASON_CAUTION = "caution"
REASON_UNKNOWN_EVENT_STATE = "unknown_event_state"
REASON_DEPOSIT_WITHDRAWAL_SUSPENDED = "deposit_withdrawal_suspended"
REASON_DELISTING_NOTICE = "delisting_notice"

BOOK_REASONS: tuple[str, ...] = (
    REASON_SPREAD_WIDE,
    REASON_DEPTH_THIN,
    REASON_STALE_BOOK,
    REASON_BOOK_UNAVAILABLE,
)
EVENT_REASONS: tuple[str, ...] = (
    REASON_WARNING,
    REASON_CAUTION,
    REASON_UNKNOWN_EVENT_STATE,
    REASON_DEPOSIT_WITHDRAWAL_SUSPENDED,
    REASON_DELISTING_NOTICE,
)
ALL_REASONS: tuple[str, ...] = BOOK_REASONS + EVENT_REASONS

# Price-rank unknown reasons (a rank is null with one of these, never zero).
PRICE_NO_RECENT_BAR = "no_recent_bar"
PRICE_NO_START_BAR = "no_start_bar"
PRICE_INVALID_CLOSE = "invalid_close"
PRICE_BENCHMARK_UNKNOWN = "benchmark_unknown"
PRICE_VALUE_COVERAGE_INCOMPLETE = "value_coverage_incomplete"
PRICE_VALUE_NULL_QUOTE_VOLUME = "value_null_quote_volume"

# Token unlocks: no source is connected (#7316). Always ``unknown``, never ``none``.
TOKEN_UNLOCK_STATE = "unknown"
TOKEN_UNLOCK_REASON = "source_absent"


def params() -> dict[str, object]:
    """The rule values stamped into every stored snapshot."""
    return {
        "rules_version": RULES_VERSION,
        "benchmark": BENCHMARK_MARKET,
        "lookbacks": [name for name, _ in LOOKBACKS],
        "value_window": "24h",
        "end_bar_max_age_seconds": int(END_BAR_MAX_AGE.total_seconds()),
        "start_bar_tolerance_seconds": int(START_BAR_TOLERANCE.total_seconds()),
        "spread_wide_bp": str(SPREAD_WIDE_BP),
        "depth_bands_bp": list(DEPTH_BANDS_BP),
        "depth_judge_band_bp": DEPTH_JUDGE_BAND_BP,
        "depth_thin_krw": str(DEPTH_THIN_KRW),
        "book_max_skew_seconds": int(BOOK_MAX_SKEW.total_seconds()),
        "notice_window_days": NOTICE_WINDOW.days,
        "notice_feed_stale_after_hours": int(
            NOTICE_FEED_STALE_AFTER.total_seconds() // 3600
        ),
    }
