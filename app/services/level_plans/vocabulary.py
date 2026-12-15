"""Closed vocabulary for level plans (hk 7464)."""

from __future__ import annotations

from decimal import Decimal
from typing import Final

#: Plan markets. ``kr`` is the KRX regular session, ``kr_nxt`` the NXT
#: pre/after-market sessions on the same instrument, ``us`` the US regular
#: session, ``us_day`` the Toss/KIS US day market, and the two crypto venues
#: are Upbit KRW and Binance USDT spot (public market data only).
MARKETS: Final[tuple[str, ...]] = (
    "kr",
    "kr_nxt",
    "us",
    "us_day",
    "upbit",
    "binance",
)

EQUITY_MARKETS: Final[frozenset[str]] = frozenset({"kr", "kr_nxt", "us", "us_day"})
CRYPTO_MARKETS: Final[frozenset[str]] = frozenset({"upbit", "binance"})
#: Markets whose plans are never live-eligible: ``binance`` has no live account
#: and no live order path. A plan for these markets is always ``mock_only``
#: whatever the watchlist or the registry says.
ALWAYS_MOCK_MARKETS: Final[frozenset[str]] = frozenset({"binance"})

#: Markets whose live eligibility additionally needs the plan strategy to be
#: ``live`` for that market in the registry (hk 8354): the US regular session,
#: whose plans the Toss live issuer acts on. ``kr``/``kr_nxt`` keep their own
#: rule (a listed symbol is live-eligible; the KIS issuer re-checks the stage).
#: ``us_day`` is not gated here: it keeps the watchlist rule it always had (a
#: listed symbol is stored ``live``), and no E1 issuer accepts those rows.
REGISTRY_LIVE_MARKETS: Final[frozenset[str]] = frozenset({"us"})

#: The strategy id a level plan carries: the E1 issuer's ``RULE_PREFIX`` and the
#: registry entry an operator promotes to ``live``. Defined here because the
#: level-plan package cannot import the gateway (static guard) and the issuer
#: imports this constant, so the string has one definition.
PLAN_STRATEGY_PREFIX: Final = "level_plan."


def plan_strategy(rule_version: str | None) -> str:
    """The registry strategy id of a plan row's rule version."""
    return f"{PLAN_STRATEGY_PREFIX}{rule_version or ''}"


QUOTE_CURRENCY: Final[dict[str, str]] = {
    "kr": "KRW",
    "kr_nxt": "KRW",
    "us": "USD",
    "us_day": "USD",
    "upbit": "KRW",
    "binance": "USDT",
}

#: The operator watchlist (hk 7454) and the strategy registry name fewer markets
#: than plans do. ``kr_nxt`` shares the ``kr`` row; ``us`` keeps its own row, and a
#: US regular plan is live-eligible only when its plan strategy is ``live`` there
#: (:data:`REGISTRY_LIVE_MARKETS`, hk 8354).
WATCHLIST_MARKET: Final[dict[str, str]] = {
    "kr": "kr",
    "kr_nxt": "kr",
    "us": "us",
    "us_day": "us_day",
    "upbit": "upbit",
    "binance": "binance",
}

SYMBOL_PATTERN: Final[dict[str, str]] = {
    "kr": r"^[0-9A-Z]{6}$",
    "kr_nxt": r"^[0-9A-Z]{6}$",
    "us": r"^[A-Z][A-Z0-9]{0,9}([.][A-Z0-9]{1,4})?$",
    "us_day": r"^[A-Z][A-Z0-9]{0,9}([.][A-Z0-9]{1,4})?$",
    "upbit": r"^KRW-[A-Z0-9]{1,20}$",
    "binance": r"^[A-Z0-9]{5,20}$",
}

PLAN_STATES: Final[tuple[str, ...]] = ("active", "watch")

#: Closed rationale vocabulary. A ``watch`` row carries one reason code drawn
#: from this tuple and may carry supporting codes; an ``active`` row carries the
#: codes that explain its numbers.
RATIONALE_CODES: Final[tuple[str, ...]] = (
    # structure inputs
    "swing_support",
    "atr_support_fallback",
    "swing_resistance",
    "atr_target_fallback",
    "atr_stop",
    "support_invalidation",
    "recent_range_target",
    # budget and bounds
    "budget_default",
    "budget_watchlist",
    "watchlist_bounds_applied",
    "watchlist_max_buy_clamped",
    "watchlist_min_sell_raised",
    "daily_plan_bounds_applied",
    "daily_plan_max_buy_clamped",
    "fx_converted_budget",
    # non-price inputs
    "flow_supportive",
    "flow_against",
    "disclosure_recent_unclassified",
    "consensus_upside",
    # coverage / attribution
    "mock_unlisted_candidate",
    "mock_venue",
    # watch reasons
    "insufficient_history",
    "bars_unavailable",
    "stale_bars",
    "price_missing",
    "zone_empty",
    "risk_too_wide",
    "target_too_close",
    "budget_below_one_share",
    "budget_below_min_notional",
    "calendar_unknown",
    "watchlist_side_sell_only",
    "watchlist_max_buy_below_zone",
    "daily_plan_row_not_actionable",
    "fx_unavailable",
    "halted_suspect",
    "symbol_not_nxt_eligible",
    "expiry_passed",
    # hk 8005: the scoring run excluded the symbol from its buy board
    "scoring_run_excluded",
    # hk 8003: a long-horizon hold has no order, so it is a watch row with this reason
    "long_horizon_hold",
    # hk 8024: held positions (the sell board). ``held_reduce`` marks the active
    # reduce row and ``held_sell_reservation_unread`` that its quantity is the held
    # quantity because the open sell orders could not be read; the others are the
    # reasons a held symbol has no order.
    "held_reduce",
    "held_sell_reservation_unread",
    "held_weak_price_basis",
    "held_net_return_below_minimum",
    "held_fully_reserved",
    "held_quantity_unknown",
    "watchlist_side_buy_only",
    # hk 8494: one symbol's plan computation raised; the batch keeps the others.
    "plan_computation_failed",
    "operator_accumulation",
    # hk 9124: the buy quantity is capped at 1% of the median traded value. ``liquidity_capped``
    # marks a row whose cap bound, ``liquidity_unknown`` one whose cap could not be
    # computed (not capped), ``illiquid`` the watch reason when the cap leaves less
    # than the venue minimum.
    "liquidity_capped",
    "liquidity_unknown",
    "illiquid",
)

WATCH_REASONS: Final[frozenset[str]] = frozenset(
    {
        "insufficient_history",
        "bars_unavailable",
        "stale_bars",
        "price_missing",
        "zone_empty",
        "risk_too_wide",
        "target_too_close",
        "budget_below_one_share",
        "budget_below_min_notional",
        "calendar_unknown",
        "watchlist_side_sell_only",
        "watchlist_max_buy_below_zone",
        "daily_plan_row_not_actionable",
        "fx_unavailable",
        "halted_suspect",
        "symbol_not_nxt_eligible",
        "expiry_passed",
        "scoring_run_excluded",
        "long_horizon_hold",
        "held_weak_price_basis",
        "held_net_return_below_minimum",
        "held_fully_reserved",
        "held_quantity_unknown",
        "watchlist_side_buy_only",
        "plan_computation_failed",
        "illiquid",
    }
)

#: Rules version written on every row. Changing any constant in ``rules``
#: requires a new value here so a stored plan always names the rule that made it.
RULES_VERSION: Final = "level-plan-v1"

# ---- level-plan-v1 constants (closed; a change is a new rules version) ------
#: Completed daily bars required before any plan can be active.
MIN_HISTORY_BARS: Final = 20
#: Bars used for structure (support/resistance swings and recent range).
LOOKBACK_BARS: Final = 60
ATR_PERIOD: Final = 14
#: A bar this many bars on each side bounds a swing point.
SWING_SPAN: Final = 2
#: Fraction of ATR below the last close where the preferred entry sits.
ENTRY_ATR_FRACTION: Final = Decimal("0.5")
#: Support fallback distance in ATRs when no swing low qualifies.
SUPPORT_ATR_FALLBACK: Final = Decimal("2")
#: Resistance/target fallback distance in ATRs above the close.
TARGET_ATR_FALLBACK: Final = Decimal("3")
#: Widest acceptable (limit - stop) / limit per market family.
MAX_RISK_FRACTION_EQUITY: Final = Decimal("0.08")
MAX_RISK_FRACTION_CRYPTO: Final = Decimal("0.15")
#: Minimum (target - limit) / limit.
MIN_TARGET_RETURN_EQUITY: Final = Decimal("0.02")
MIN_TARGET_RETURN_CRYPTO: Final = Decimal("0.015")
#: Applied to the budget when a non-price input argues against the trade. The
#: multiplier only shrinks, never grows, a plan.
FLOW_AGAINST_SIZE_MULTIPLIER: Final = Decimal("0.5")
UNCLASSIFIED_DISCLOSURE_SIZE_MULTIPLIER: Final = Decimal("0.5")
#: Consensus upside (%) from which the target-price input is recorded.
CONSENSUS_UPSIDE_THRESHOLD_PCT: Final = Decimal("10")
#: Sessions a plan stays valid for equity markets; days for crypto.
EQUITY_EXPIRY_SESSIONS: Final = 5
CRYPTO_EXPIRY_DAYS: Final = 3
#: Bars older than this at the cutoff are stale and no active plan is made.
EQUITY_STALE_AFTER_DAYS: Final = 7
CRYPTO_STALE_AFTER_DAYS: Final = 2
#: Binance spot venue minimum notional (USDT), conservative for small-cap
#: symbol filters whose exact MIN_NOTIONAL is fetched live by the executor.
BINANCE_MIN_NOTIONAL_USDT: Final = Decimal("5")
#: Upbit KRW market minimum order amount (orders/chance ``market.bid.min_total``).
#: The same figure the daily-plan validator and the Upbit strategy constants use;
#: the plan layer revalidates against the venue at order time.
UPBIT_KRW_MIN_ORDER_KRW: Final = Decimal("5000")
#: hk 9124: a buy plan's quantity never exceeds this fraction of the median traded
#: value of the last ``LIQUIDITY_WINDOW_BARS`` completed bars (in quantity at the buy
#: limit). Changing either is a new rules version.
LIQUIDITY_CAP_FRACTION: Final = Decimal("0.01")
LIQUIDITY_WINDOW_BARS: Final = 20
#: Decimal places for crypto quantities (Upbit trades to 8 places).
CRYPTO_QTY_STEP: Final = Decimal("1e-8")
#: Default whole-market plan budget when no watchlist row applies, in the
#: market's quote currency.
DEFAULT_BUDGET: Final[dict[str, Decimal]] = {
    "kr": Decimal("1500000"),
    "kr_nxt": Decimal("1500000"),
    "us": Decimal("1000"),
    "us_day": Decimal("1000"),
    "upbit": Decimal("100000"),
    "binance": Decimal("100"),
}

# ---------------------------------------------------------------------------
# Plan v2 (hk 8002 plumbing, hk 8003 rule). Closed vocabularies for the stored v2
# fields. The rule that fills them is ``trigger_rules``; the migrations repeat these
# literals and tests compare the two.
# ---------------------------------------------------------------------------

#: Trading session a plan row is meant to trade in. ``us_day`` is the Toss/KIS
#: US day market (a plan market of its own); the other values are the sessions
#: the daily plan and the E1 intent already use.
PLAN_SESSIONS: Final[tuple[str, ...]] = (
    "krx_regular",
    "nxt_pre",
    "nxt_after",
    "us_pre",
    "us_regular",
    "us_post",
    "us_day",
    "crypto_24h",
)
#: Venue. The values match the candidate-scoring run venues, plus ``US_DAY``.
PLAN_VENUES: Final[tuple[str, ...]] = (
    "KRX",
    "NXT",
    "US",
    "US_DAY",
    "UPBIT",
    "BINANCE",
)
#: Which account class the plan is eligible for. ``live`` means the operator
#: listed the symbol (``mock_only`` is false); ``demo`` is the Binance demo
#: host; ``shadow`` is reserved for record-only plans.
ACCOUNT_TYPES: Final[tuple[str, ...]] = ("live", "mock", "demo", "shadow")
PLAN_SIDES: Final[tuple[str, ...]] = ("buy", "reduce")
HORIZONS: Final[tuple[str, ...]] = ("short", "long")
#: Long-horizon judgement of a held position (``None`` when not yet judged).
JUDGEMENTS: Final[tuple[str, ...]] = ("hold", "reduce", "exit")
THESIS_STATES: Final[tuple[str, ...]] = ("intact", "weakened", "broken", "unreviewed")
#: What starts the order. ``price_at_or_below``/``price_at_or_above`` are the hk 8002
#: kinds (no reference price named); rows stored then keep them. hk 8003 adds the
#: two kinds of the v2 rule (``trigger_rules``): ``ask_at_or_below`` (buy, best ask
#: against the buy limit) and ``bid_target_or_stop`` (reduce, best bid against the
#: target with depth, or the stop).
TRIGGER_KINDS: Final[tuple[str, ...]] = (
    "price_at_or_below",
    "price_at_or_above",
    "ask_at_or_below",
    "bid_target_or_stop",
)
#: How the order price is chosen once triggered. ``limit_zone`` (hk 8002) is a
#: limit priced between ``lower_bound`` and ``upper_bound``. hk 8003: ``limit_at_plan``
#: is a limit at ``lower_bound`` (the buy limit) that never exceeds ``upper_bound``;
#: ``limit_at_bid`` is a limit at the best bid clamped into
#: ``[lower_bound, upper_bound]`` (= ``[stop, target]``).
PRICE_METHODS: Final[tuple[str, ...]] = ("limit_zone", "limit_at_plan", "limit_at_bid")

#: The (market, venue, session) combinations a row may carry.
MARKET_VENUE_SESSIONS: Final[tuple[tuple[str, str, str], ...]] = (
    ("kr", "KRX", "krx_regular"),
    ("kr_nxt", "NXT", "nxt_pre"),
    ("kr_nxt", "NXT", "nxt_after"),
    ("us", "US", "us_pre"),
    ("us", "US", "us_regular"),
    ("us", "US", "us_post"),
    ("us_day", "US_DAY", "us_day"),
    ("upbit", "UPBIT", "crypto_24h"),
    ("binance", "BINANCE", "crypto_24h"),
)


#: The mock account whose plan set is built apart from the live one (hk 8051).
MOCK_ACCOUNT: Final = "kis_mock"


def live_batch_predicate(alias: str = "") -> str:
    """SQL that keeps a batch read on the live plan set (hk 8051).

    A mock-account batch (``params.account = kis_mock``) is stored under the same
    market as the live batch, so a market-level "newest batch" read would return
    it and hide the live plans. Every live reader of ``public.level_plan_batches``
    adds this predicate; the mock set is read by plan id (the E1 issuer) only.
    """
    prefix = f"{alias}." if alias else ""
    return f"{prefix}params ->> 'account' IS DISTINCT FROM '{MOCK_ACCOUNT}'"
