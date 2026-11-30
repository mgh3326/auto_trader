"""Fixed rules for the Upbit virtual fill and first-capture retro (hk 7591).

Everything here is a virtual judgement over stored data. Nothing in this package
places, previews, cancels or changes an order, and nothing reads a broker.

Stamped into every report as ``RULES_VERSION``: a change to any value below is a
new version.
"""

from __future__ import annotations

from datetime import timedelta, timezone
from decimal import Decimal

RULES_VERSION = "hk7591-v1"

#: Upbit KRW-market fee per side. Buys pay it in KRW on the notional; sells lose
#: it from the proceeds. Same value as ``app/services/upbit_intraday_shadow``.
FEE_RATE_PER_SIDE = Decimal("0.0005")

#: A book is usable at a decision only when it was received no later than the
#: decision and no earlier than the decision minus this age. Matches the stale
#: book limit of the candidate snapshot (hk 7356).
BOOK_MAX_AGE = timedelta(seconds=5)

#: Crypto volume precision on Upbit. Quantities are rounded down to it.
QUANTITY_QUANT = Decimal("0.00000001")

#: The KST civil day the surge retro reads (Asia/Seoul, UTC+9, no DST).
KST = timezone(timedelta(hours=9))

#: Default symbols of the 2026-11-30 surge retro.
RETRO_SYMBOLS: tuple[str, ...] = ("EUL", "GEOD", "CASHCAT", "ELSA")

#: Book sources. A recorder frame carries the displayed top-level size; a stored
#: candidate snapshot carries only the top prices and band depth, not the size.
SOURCE_RECORDER = "recorder_frame"
SOURCE_SNAPSHOT = "stored_snapshot"
SOURCE_NONE = "none"

# Closed fill outcome vocabulary. Each one is separate: an unfilled order, a
# missing book and a missing size never share a value.
OUTCOME_FILLED = "filled"
OUTCOME_PARTIAL = "partially_filled"
#: The displayed top price does not cross the limit. Resting fills are not modeled.
OUTCOME_NOT_CROSSED = "no_fill_not_crossed"
#: No usable book at the decision time: the fill is unknown, never zero.
OUTCOME_NO_BOOK = "no_fill_no_book"
#: The limit crosses the displayed top price but the top-level size is not
#: recorded, so the filled quantity cannot be proved.
OUTCOME_SIZE_UNKNOWN = "fill_size_unknown"
#: Buy only: the available KRW cannot buy one unit at the top ask with fee.
OUTCOME_ZERO_FUNDS = "zero_funds"
#: Sell only: no holdings were confirmed at or before the decision time.
OUTCOME_NO_CONFIRMED_HOLDINGS = "no_confirmed_holdings"

FILL_OUTCOMES: tuple[str, ...] = (
    OUTCOME_FILLED,
    OUTCOME_PARTIAL,
    OUTCOME_NOT_CROSSED,
    OUTCOME_NO_BOOK,
    OUTCOME_SIZE_UNKNOWN,
    OUTCOME_ZERO_FUNDS,
    OUTCOME_NO_CONFIRMED_HOLDINGS,
)

#: Reasons that explain a fill outcome. Free text is never stored in a result.
REASON_NO_BOOK_AT_DECISION = "no_book_at_decision"
REASON_BOOK_AFTER_DECISION = "book_received_after_decision"
REASON_NO_ASK = "no_ask_displayed"
REASON_NO_BID = "no_bid_displayed"
REASON_TOP_SIZE_ZERO = "top_size_zero"
REASON_TOP_SIZE_UNRECORDED = "top_size_unrecorded"
REASON_ASK_ABOVE_LIMIT = "ask_above_limit"
REASON_BID_BELOW_LIMIT = "bid_below_limit"
REASON_FUNDS_BELOW_ONE_UNIT = "funds_below_one_unit"
REASON_NO_HOLDINGS = "no_holdings_confirmed"
REASON_HOLDINGS_AFTER_DECISION = "holdings_confirmed_after_decision"
REASON_HOLDINGS_ZERO = "holdings_zero"
REASON_CAPPED_BY_FUNDS = "quantity_capped_by_funds"
REASON_CAPPED_BY_HOLDINGS = "quantity_capped_by_holdings"

#: Closed vocabulary of the closed reasons a candidate row may carry (hk 7356).
CANDIDATE_REASONS: tuple[str, ...] = (
    "spread_wide",
    "depth_thin",
    "stale_book",
    "book_unavailable",
    "warning",
    "caution",
    "unknown_event_state",
    "deposit_withdrawal_suspended",
    "delisting_notice",
)
