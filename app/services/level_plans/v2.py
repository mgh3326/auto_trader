"""Plan v2 fields: the stored shape ``level-plan-v1`` numbers map into (hk 8002, 8003).

:func:`derive` is the hk 8002 mapping from what a v1 plan already says (market,
state, buy zone, ``mock_only``, cutoff) to the v2 fields. It is kept as it was for
the read API, which derives fields for rows stored before v2: such a row must not
claim a rule that did not exist when it was stored.

hk 8003 adds the rule-bearing mappings the store writes: :func:`derive_buy`,
:func:`derive_reduce` and :func:`derive_long_hold`. They take their trigger and
order price from :mod:`app.services.level_plans.trigger_rules`.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from app.services.level_plans import trigger_rules
from app.services.level_plans.vocabulary import MARKET_VENUE_SESSIONS

__all__ = [
    "PlanV2",
    "derive",
    "derive_buy",
    "derive_for_store",
    "derive_long_hold",
    "derive_reduce",
    "plain",
]

_KST = ZoneInfo("Asia/Seoul")
#: NXT pre-market closes at 08:50 KST; a ``kr_nxt`` plan built before then is for
#: the pre-market, any later one is for the after-market (hk 7625 windows).
_NXT_PRE_END_MINUTES = 8 * 60 + 50

_VENUE = {
    "kr": "KRX",
    "kr_nxt": "NXT",
    "us": "US",
    "us_day": "US_DAY",
    "upbit": "UPBIT",
    "binance": "BINANCE",
}
_SESSION = {
    "kr": "krx_regular",
    "us": "us_regular",
    "us_day": "us_day",
    "upbit": "crypto_24h",
    "binance": "crypto_24h",
}


def plain(value: Decimal | None) -> str | None:
    """Exact decimal text without exponent or padding (``118000``, ``0.01``)."""
    if value is None:
        return None
    return format(value.normalize(), "f")


@dataclass(frozen=True, slots=True)
class PlanV2:
    session: str
    venue: str
    account_type: str
    side: str
    rule_version: str
    horizon: str
    trigger_kind: str | None
    trigger_params: dict[str, str] | None
    price_method: str | None
    price_lower: Decimal | None
    price_upper: Decimal | None
    judgement: str | None = None
    thesis_state: str | None = None
    next_review_date: str | None = None
    #: Parameters of the order price method (hk 8003): the reduce method's stop and
    #: slippage bound. ``None`` for the buy limit and for every pre-rule row.
    price_params: dict[str, str] | None = None


def derive(
    *,
    market: str,
    state: str,
    buy_limit_price: Decimal | None,
    buy_max_price: Decimal | None,
    mock_only: bool,
    cutoff_at: datetime,
    rules_version: str,
) -> PlanV2:
    """Map one ``level-plan-v1`` plan into the v2 fields."""
    session = _session(market, cutoff_at)
    venue = _VENUE[market]
    if (market, venue, session) not in MARKET_VENUE_SESSIONS:  # pragma: no cover
        raise ValueError(f"no v2 mapping for {market}/{venue}/{session}")
    active = state == "active"
    return PlanV2(
        session=session,
        venue=venue,
        account_type=_account_type(market, mock_only),
        side="buy",
        rule_version=rules_version,
        horizon="short",
        trigger_kind="price_at_or_below" if active else None,
        trigger_params=(
            {"price": plain(buy_limit_price)}
            if active and buy_limit_price is not None
            else None
        ),
        price_method="limit_zone" if active else None,
        price_lower=buy_limit_price if active else None,
        price_upper=buy_max_price if active else None,
    )


def _session(market: str, cutoff_at: datetime) -> str:
    if market == "kr_nxt":
        local = cutoff_at.astimezone(_KST)
        pre = local.hour * 60 + local.minute < _NXT_PRE_END_MINUTES
        return "nxt_pre" if pre else "nxt_after"
    return _SESSION[market]


def _account_type(market: str, mock_only: bool) -> str:
    if not mock_only:
        return "live"
    return "demo" if market == "binance" else "mock"


def derive_for_store(
    *,
    scoring_board: str | None,
    market: str,
    state: str,
    buy_limit_price: Decimal | None,
    buy_max_price: Decimal | None,
    quantity: Decimal | None,
    mock_only: bool,
    cutoff_at: datetime,
    rules_version: str,
) -> PlanV2:
    """The mapping the writer stores for one plan.

    A plan built from a **sell-board** row (a held symbol, hk 7906/8005) still
    carries buy-zone numbers, but it is not a buy to act on: it keeps the hk 8002
    mapping, whose trigger (``price_at_or_below``) names no quote and so never
    starts an order. Every other plan, from the buy board or the screener, gets the
    buy rule. Reduce rows are not written yet.
    """
    if scoring_board == "sell":
        return derive(
            market=market,
            state=state,
            buy_limit_price=buy_limit_price,
            buy_max_price=buy_max_price,
            mock_only=mock_only,
            cutoff_at=cutoff_at,
            rules_version=rules_version,
        )
    return derive_buy(
        market=market,
        state=state,
        buy_limit_price=buy_limit_price,
        buy_max_price=buy_max_price,
        quantity=quantity,
        mock_only=mock_only,
        cutoff_at=cutoff_at,
    )


def _scope(market: str, cutoff_at: datetime) -> tuple[str, str]:
    session = _session(market, cutoff_at)
    venue = _VENUE[market]
    if (market, venue, session) not in MARKET_VENUE_SESSIONS:  # pragma: no cover
        raise ValueError(f"no v2 mapping for {market}/{venue}/{session}")
    return session, venue


def derive_buy(
    *,
    market: str,
    state: str,
    buy_limit_price: Decimal | None,
    buy_max_price: Decimal | None,
    quantity: Decimal | None,
    mock_only: bool,
    cutoff_at: datetime,
) -> PlanV2:
    """The buy method (hk 8003): ask trigger, limit at the buy limit, never above max.

    A ``watch`` plan carries no trigger and no order price, as before.
    """
    session, venue = _scope(market, cutoff_at)
    base = {
        "session": session,
        "venue": venue,
        "account_type": _account_type(market, mock_only),
        "side": "buy",
        "rule_version": trigger_rules.RULE_VERSION,
        "horizon": "short",
    }
    incomplete = buy_limit_price is None or buy_max_price is None or quantity is None
    if state != "active" or incomplete:
        # A watch plan has no order. An active plan missing a number is not
        # expressible as one; it is stored without a trigger so the table's own
        # CHECKs reject it, as they did before the rule existed.
        return PlanV2(
            **base,
            trigger_kind=None,
            trigger_params=None,
            price_method=None,
            price_lower=None,
            price_upper=None,
        )
    assert buy_limit_price is not None and buy_max_price is not None
    assert quantity is not None
    rule = trigger_rules.buy_rule(
        session=session,
        venue=venue,
        buy_limit=buy_limit_price,
        buy_max=buy_max_price,
        quantity=quantity,
    )
    return PlanV2(
        **base,
        trigger_kind=rule.trigger_kind,
        trigger_params=rule.trigger_params,
        price_method=rule.price_method,
        price_lower=rule.price_lower,
        price_upper=rule.price_upper,
    )


def derive_reduce(
    *,
    market: str,
    target: Decimal,
    stop: Decimal,
    quantity: Decimal,
    held_quantity: Decimal | None,
    mock_only: bool,
    cutoff_at: datetime,
) -> PlanV2:
    """The reduce method (hk 8003) for a held symbol of the sell board.

    Raises :class:`trigger_rules.RuleRefused` when the held quantity is unknown or
    smaller than ``quantity``. The producer does not write reduce rows yet (see the
    contract); this is the mapping it will use once held quantity is provable.
    """
    session, venue = _scope(market, cutoff_at)
    rule = trigger_rules.reduce_rule(
        market=market,
        session=session,
        venue=venue,
        target=target,
        stop=stop,
        quantity=quantity,
        held_quantity=held_quantity,
    )
    return PlanV2(
        session=session,
        venue=venue,
        account_type=_account_type(market, mock_only),
        side="reduce",
        rule_version=trigger_rules.RULE_VERSION,
        horizon="short",
        trigger_kind=rule.trigger_kind,
        trigger_params=rule.trigger_params,
        price_method=rule.price_method,
        price_lower=rule.price_lower,
        price_upper=rule.price_upper,
        price_params=rule.price_params,
    )


def derive_long_hold(
    *,
    market: str,
    thesis_state: str,
    cutoff_at: datetime,
    session_date: date,
    mock_only: bool,
) -> PlanV2:
    """A long-horizon row: judgement from the thesis state, no trigger, no order.

    ``hold`` is the only judgement stored here: a hold row starts no order, so it is
    stored as ``watch`` with reason ``long_horizon_hold``. An order for a ``reduce``
    or ``exit`` judgement is the reduce row's job. ``session_date`` is the batch's
    market session date (not the UTC date of the cutoff).
    """
    session, venue = _scope(market, cutoff_at)
    verdict = trigger_rules.judge_long_horizon(
        thesis_state=thesis_state, as_of=session_date
    )
    if verdict.judgement != "hold":
        # reduce/exit judgements need an order (the short reduce row), and a no-order
        # row without a reason code is not a storable row.
        raise trigger_rules.RuleRefused("long_row_is_hold_only")
    return PlanV2(
        session=session,
        venue=venue,
        account_type=_account_type(market, mock_only),
        side="reduce",
        rule_version=trigger_rules.RULE_VERSION,
        horizon="long",
        trigger_kind=None,
        trigger_params=None,
        price_method=None,
        price_lower=None,
        price_upper=None,
        judgement=verdict.judgement,
        thesis_state=verdict.thesis_state,
        next_review_date=verdict.next_review_date.isoformat(),
    )
