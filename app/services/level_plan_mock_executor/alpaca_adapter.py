"""Alpaca paper venue adapter for the level-plan mock executor (hk 8212).

Same decision core, second venue. Orders are whole-share DAY limits on the
Alpaca PAPER endpoint only; pre-market and after-hours orders carry
``extended_hours`` (hk 6497: limit + day, never fractional). The quote is the
data API's latest IEX quote with its exchange timestamp; its session label
(``us_pre`` / ``us_regular`` / ``us_post``) comes from the XNYS calendar, so a
quote is only ever read in the plan's own session. Fills are proven from the
order resource *and* the account's FILL activities, never from a response alone.

Gates are the existing ones: ``UsPaperBroker`` (``MOCK_STRATEGY_US_ENABLED`` and
``ALPACA_PAPER_AUTOMATED_SUBMIT_ENABLED``, exact paper URL, expected account
suffixes) plus per-call ``confirm``. No live module is imported.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal
from itertools import pairwise
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from app.services.brokers.alpaca.config import AlpacaPaperSettings
from app.services.brokers.alpaca.endpoints import DATA_BASE_URL
from app.services.brokers.alpaca.exceptions import (
    AlpacaPaperRequestError,
)
from app.services.brokers.alpaca.schemas import Fill, Order, OrderRequest
from app.services.level_plan_mock_executor.adapter import VenueRules
from app.services.level_plan_mock_executor.constants import VENUE_ALPACA_PAPER
from app.services.level_plan_mock_executor.entry_ab import BAR_LENGTH, Bar
from app.services.level_plan_mock_executor.journal import leg_of_client_order_id
from app.services.level_plans import trigger_rules
from app.services.market_events.session_calendar import regular_session_bounds
from app.services.mock_strategy.crypto_brokers import FillEvidence
from app.services.mock_strategy.crypto_orders import MarketRules, positive
from app.services.mock_strategy.us_broker import (
    PreDispatchRefusal,
    UsPaperBroker,
    require_enabled,
)

ET = ZoneInfo("America/New_York")
PRE_OPEN = time(4, 0)
POST_CLOSE = time(20, 0)
SESSION_PRE, SESSION_REGULAR, SESSION_POST = "us_pre", "us_regular", "us_post"
CLOCK_MAX_AGE = timedelta(seconds=60)
QUOTE_FEED = "iex"
#: IEX is the only feed this adapter reads and it trades 08:00-17:00 ET, so no
#: quote exists (and no quote-driven order may start) outside that window even
#: though Alpaca paper accepts extended-hours orders from 04:00 to 20:00 ET.
QUOTE_WINDOW_START = time(8, 0)
QUOTE_WINDOW_END = time(17, 0)
#: How long a read quote may authorize a send (covers the preflight round trips).
AUTHORIZATION_MAX_AGE = timedelta(seconds=10)
#: A quote authorizes a send only if its exchange timestamp was this fresh when it
#: was read (the same 5 s every level-plan trigger carries as max_quote_age_seconds).
QUOTE_MAX_AGE = timedelta(seconds=5)
#: Needed to trust an ACTIVE account as allowed to trade (like UsPaperBroker).
PERMISSION_FIELDS = frozenset({"trading_blocked", "account_blocked"})
#: Sentinel for ``free_balance``: the account's buying power (a ticker named USD
#: is a valid equity symbol and must never be read as cash).
CASH_USD = "cash:USD"

#: Alpaca order statuses this adapter reads. Anything else is refused, never guessed.
NONTERMINAL = frozenset(
    {
        "new",
        "accepted",
        "pending_new",
        "accepted_for_bidding",
        "partially_filled",
        "done_for_day",
        "pending_cancel",
        "pending_replace",
        "stopped",
        "suspended",
        "calculated",
        "held",
    }
)
TERMINAL = frozenset({"filled", "canceled", "expired", "rejected"})
#: Statuses from which no fill can exist yet, so an absent ``filled_qty`` is zero.
#: Anywhere else (canceled/expired/partially_filled/...) an absent cumulative fill
#: quantity is missing evidence, never a zero fill.
NO_FILL_POSSIBLE = frozenset(
    {"new", "accepted", "pending_new", "accepted_for_bidding", "rejected"}
)
#: A cancel answered with these means "nothing left to cancel"; the order query decides.
CANCEL_BENIGN_STATUS = frozenset({404, 422})
_FRACTION = re.compile(r"(\.\d{6})\d+")


def us_session(at: datetime) -> str | None:
    """The Alpaca-tradable session ``at`` falls in, or ``None`` (closed/holiday).

    An early-close day (regular close before 16:00 ET, e.g. the Friday after
    Thanksgiving) has no after-hours session at Alpaca, so ``us_post`` is not
    offered there.
    """
    if at.utcoffset() is None:
        raise ValueError("timezone-aware time required")
    local = at.astimezone(ET)
    bounds = regular_session_bounds("us", local.date())
    if bounds is None:
        return None
    open_utc, close_utc = bounds
    utc = at.astimezone(UTC)
    if open_utc <= utc < close_utc:
        return SESSION_REGULAR
    pre_start = datetime.combine(local.date(), PRE_OPEN, tzinfo=ET)
    post_end = datetime.combine(local.date(), POST_CLOSE, tzinfo=ET)
    if pre_start <= local < open_utc.astimezone(ET):
        return SESSION_PRE
    close_local = close_utc.astimezone(ET)
    if close_local.time() >= time(16, 0) and close_local <= local < post_end:
        return SESSION_POST
    return None


def us_tick(price: Decimal) -> Decimal:
    """Alpaca equity limit increments: cents from one dollar, 0.0001 below."""
    return Decimal("0.01") if price >= 1 else Decimal("0.0001")


class UsVenueRules(VenueRules):
    """Venue rules whose tick depends on the price (sub-dollar prices differ)."""

    def price_down(self, price: Decimal) -> Decimal:
        return _snap(price, ROUND_FLOOR)

    def price_up(self, price: Decimal) -> Decimal:
        return _snap(price, ROUND_CEILING)


def _snap(price: Decimal, rounding: str) -> Decimal:
    price = positive(price)
    tick = us_tick(price)
    return positive((price / tick).to_integral_value(rounding=rounding) * tick)


def _timestamp(value: object) -> datetime:
    text = _FRACTION.sub(r"\1", str(value)).replace("Z", "+00:00")
    parsed = datetime.fromisoformat(text)
    if parsed.utcoffset() is None:
        raise ValueError("quote timestamp has no timezone")
    return parsed


def _rfc3339(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _bar(raw: Any) -> Bar:
    start = _timestamp(raw["t"])
    if start.second or start.microsecond or start.minute % 5:
        raise ValueError("bar start is not on a 5-minute boundary")
    high, low, close = (positive(raw[key]) for key in ("h", "l", "c"))
    if not low <= close <= high:
        raise ValueError("bar prices are inconsistent")
    return Bar(start, high, low, close)


def _resting_target_above(
    order: Order, price: Decimal, sibling_targets: frozenset[str]
) -> bool:
    """A journaled sibling-style target strictly above this buy limit (hk 8466)."""
    return (
        order.client_order_id in sibling_targets
        and order.type == "limit"
        and order.limit_price is not None
        and order.limit_price > price
    )


def _in_quote_window(at: datetime) -> bool:
    return QUOTE_WINDOW_START <= at.astimezone(ET).time() < QUOTE_WINDOW_END


def time_in_force_for(client_order_id: str) -> str:
    """Targets rest ``gtc`` (a DAY target would be cancelled at the close and the
    one-target-per-episode rule could never re-arm it); entries and stops are
    quote-driven session orders and stay ``day`` (the only form ``extended_hours``
    allows)."""
    return "gtc" if leg_of_client_order_id(client_order_id) == "target" else "day"


def _order_evidence(
    order: Order,
    *,
    symbol: str,
    side: str,
    qty: Decimal,
    price: Decimal,
    cid: str,
    tif: str | None = None,
) -> FillEvidence:
    status = order.status
    if status not in NONTERMINAL | TERMINAL:
        raise ValueError(f"unsupported broker order status {status!r}")
    if (
        order.symbol != symbol
        or order.side != side
        or order.type != "limit"
        or order.time_in_force != (tif or time_in_force_for(cid))
        or order.client_order_id != cid
        or not order.id
    ):
        raise ValueError("broker order identity mismatch")
    if order.qty != qty or order.limit_price != price:
        raise ValueError("broker order size/price mismatch")
    if order.filled_qty is None and status not in NO_FILL_POSSIBLE:
        raise ValueError("order without cumulative fill quantity")
    filled = Decimal(0) if order.filled_qty is None else order.filled_qty
    if not filled.is_finite() or filled < 0 or filled > qty:
        raise ValueError("invalid broker fill quantity")
    if status == "filled" and filled != qty:
        raise ValueError("incomplete filled response")
    average = None
    if filled:
        if order.filled_avg_price is None:
            raise ValueError("filled order without average price")
        average = positive(order.filled_avg_price)
    return FillEvidence(order.id, status.upper(), filled, average, status in TERMINAL)


@dataclass(frozen=True)
class AlpacaFillEvidence(FillEvidence):
    activities: tuple[Fill, ...] = ()

    @property
    def first_fill_at(self) -> datetime | None:
        times = []
        for fill in self.activities:
            if (
                fill.transaction_time is None
                or fill.transaction_time.utcoffset() is None
            ):
                return None
            times.append(fill.transaction_time)
        return min(times, default=None)


class AlpacaPaperLimitAdapter:
    """Whole-share Alpaca paper limits over the gated ``UsPaperBroker``."""

    venue = VENUE_ALPACA_PAPER
    quote_session = "us_clock"  # per quote, from the XNYS calendar
    quote_venue = "US"

    def __init__(
        self,
        broker: Any,
        data_client: httpx.AsyncClient,
        *,
        account_ref: str,
        clock: Callable[[], datetime] | None = None,
    ):
        self.broker = broker
        self.service = broker.service
        self.data = data_client
        self.account_ref = account_ref
        self._clock = clock or (lambda: datetime.now(UTC))
        #: symbol -> (session, fetched_at) of the last quote read for it.
        self._authorized: dict[str, tuple[str, datetime]] = {}

    #: Alpaca client ids carry the account identity (journal rows of another paper
    #: account can never be reused, claimed or sent under this account).
    bind_account_to_client_id = True
    #: Raised only before the POST boundary; the runner records it as a proven
    #: no-order outcome (never as an ambiguous send).
    pre_dispatch_refusal_types = (PreDispatchRefusal,)

    # ----- reads --------------------------------------------------------
    async def rules(self, symbol: str) -> VenueRules:
        asset = await self.service.get_asset(symbol)
        if (
            asset.symbol != symbol
            or asset.asset_class != "us_equity"
            or asset.status != "active"
            or not asset.tradable
        ):
            raise ValueError("asset not tradable US equity")
        whole = MarketRules(Decimal(1), Decimal(1), Decimal(1))
        return UsVenueRules(whole, Decimal("0.01"))

    async def quote(self, symbol: str) -> trigger_rules.Quote:
        # a failed or one-sided read must never leave an earlier authorization behind
        self._authorized.pop(symbol, None)
        response = await self.data.get(
            f"/v2/stocks/{symbol}/quotes/latest", params={"feed": QUOTE_FEED}
        )
        response.raise_for_status()
        # Exact decimals: the JSON floats are never turned into binary floats.
        body = json.loads(response.text, parse_float=Decimal)
        if body.get("symbol") != symbol:
            raise ValueError("quote symbol mismatch")
        raw = body["quote"]
        observed = _timestamp(raw["t"])
        local = observed.astimezone(ET).time()
        if not QUOTE_WINDOW_START <= local < QUOTE_WINDOW_END:
            raise ValueError("quote outside the IEX feed hours")
        session = us_session(observed)
        # Bid depth is left unknown: the data API reports sizes in round lots.
        quote = trigger_rules.Quote(
            session=session or "us_closed",
            venue=self.quote_venue,
            observed_at=observed,
            best_bid=positive(raw["bp"]),
            best_ask=positive(raw["ap"]),
            bid_depth=None,
        )
        # Only an accepted, fresh quote (by its exchange timestamp) authorizes a
        # send; any later read of this symbol replaces or clears the authorization.
        fetched_at = self._clock()
        age = fetched_at - observed
        if session is not None and timedelta(0) <= age <= QUOTE_MAX_AGE:
            self._authorized[symbol] = (session, fetched_at)
        else:
            self._authorized.pop(symbol, None)
        return quote

    async def bars_5m(
        self, symbol: str, *, start: datetime, end: datetime
    ) -> list[Bar]:
        """IEX 5-minute bars starting in ``[start, end]``, oldest first.

        A partial page, an unaligned or disordered bar is an error: no signal may
        be read from an incomplete session.
        """
        response = await self.data.get(
            f"/v2/stocks/{symbol}/bars",
            params={
                "timeframe": f"{int(BAR_LENGTH.total_seconds() // 60)}Min",
                "feed": QUOTE_FEED,
                "adjustment": "raw",
                "start": _rfc3339(start),
                "end": _rfc3339(end),
                "limit": 1000,
            },
        )
        response.raise_for_status()
        body = json.loads(response.text, parse_float=Decimal)
        if body.get("symbol") != symbol:
            raise ValueError("bars symbol mismatch")
        if body.get("next_page_token"):
            raise ValueError("bars page is incomplete")
        bars = [_bar(raw) for raw in body.get("bars") or []]
        starts = [bar.start for bar in bars]
        if any(later <= earlier for earlier, later in pairwise(starts)):
            raise ValueError("bars are not strictly ordered")
        if any(not start <= value <= end for value in starts):
            raise ValueError("bar outside the requested window")
        return bars

    async def free_balance(self, asset: str) -> Decimal:
        """Buying power for ``CASH_USD``. Share counts are never read from the account:
        the executor sizes and exits only from its own journaled fills (ESC 742990)."""
        if asset != CASH_USD:
            raise ValueError("only the account cash is read from the broker")
        return (await self.service.get_cash()).buying_power

    async def _opposite_open_orders(self, symbol: str, side: str) -> list[Order]:
        """Open orders of the opposite side of ``side`` for ``symbol``, API-filtered."""
        opposite = "sell" if side == "buy" else "buy"
        return await self.service.list_open_orders(symbol=symbol, side=opposite)

    def _authorization_problem(
        self, symbol: str, *, check_age: bool = True
    ) -> str | None:
        """Why the last quote of ``symbol`` no longer authorizes a send now."""
        read = self._authorized.get(symbol)
        if read is None:
            return "no_authorizing_quote"
        session, fetched_at = read
        now = self._clock()
        if us_session(now) != session:
            return "session_changed_since_quote"
        if check_age and not timedelta(0) <= now - fetched_at <= AUTHORIZATION_MAX_AGE:
            return "quote_authorization_expired"
        return None

    async def send_preflight(
        self,
        symbol: str,
        side: str,
        qty: Decimal,
        price: Decimal,
        client_order_id: str,
        *,
        sibling_targets: frozenset[str] = frozenset(),
        plan_session: str | None = None,
        resting_target: bool = False,
    ) -> str | None:
        """Typed no-POST refusal reason; ``None`` when the order may be sent.

        Targets are not quote-driven (they follow a proven fill), rest ``gtc`` and
        may be sent in any session; entries and stops need the authorizing quote,
        which is re-checked last, after every round trip below.

        ``sibling_targets`` are client ids the entry A/B journal proves to be the
        other entry style's targets; only such a resting sell priced strictly above
        this buy does not trip the netting guard (design decision hk 8466).
        """
        try:
            require_enabled()
        except PreDispatchRefusal:
            return "alpaca_paper_gates_off"
        leg = leg_of_client_order_id(client_order_id)
        quote_driven = leg != "target" if plan_session is None else not resting_target
        session = us_session(self._clock())
        if plan_session is not None and plan_session != session:
            return "us_session_closed"
        if quote_driven:
            if session is None:
                return "us_session_closed"
            if not _in_quote_window(self._clock()):
                # the same wall-clock cutoff place_limit enforces: refuse before the
                # claim so the leg stays planned instead of burning an attempt
                return "outside_iex_quote_window"
            if session == SESSION_REGULAR:
                clock = await self.service.get_clock()
                if (
                    clock.timestamp.utcoffset() is None
                    or abs(self._clock() - clock.timestamp) > CLOCK_MAX_AGE
                ):
                    return "paper_clock_stale"
                if not clock.is_open:
                    return "paper_market_closed"
        account = await self.service.get_account()
        if (
            account.status != "ACTIVE"
            or not PERMISSION_FIELDS <= account.model_fields_set
            or account.trading_blocked
            or account.account_blocked
        ):
            return "paper_account_not_active"
        asset = await self.service.get_asset(symbol)
        if (
            asset.status != "active"
            or not asset.tradable
            or (
                plan_session is not None
                and (asset.symbol != symbol or asset.asset_class != "us_equity")
            )
        ):
            return "asset_not_tradable"
        if side == "buy":
            # Netting guard: a resting opposite-side order (another executor's short)
            # would be covered by this buy. Shares are never read from the account.
            if any(
                not _resting_target_above(order, price, sibling_targets)
                for order in await self._opposite_open_orders(symbol, side)
            ):
                return "opposite_open_order"
            if plan_session is not None:
                position = await self.service.get_position(symbol)
                if position is not None and (
                    position.symbol != symbol
                    or position.side != "long"
                    or not position.qty.is_finite()
                    or position.qty < 0
                ):
                    return "opposite_account_position"
            if await self.free_balance(CASH_USD) < qty * price:
                return "insufficient_buying_power"
        if plan_session is not None and side == "sell":
            if await self._opposite_open_orders(symbol, side):
                return "opposite_open_order"
            position = await self.service.get_position(symbol)
            if (
                position is None
                or position.symbol != symbol
                or position.side != "long"
                or position.qty_available is None
                or not position.qty_available.is_finite()
                or qty > position.qty_available
            ):
                return "insufficient_sellable_quantity"
        if quote_driven:
            # last: the reads above may have taken seconds, so the wall-clock window
            # and the authorization are both judged after them
            if not _in_quote_window(self._clock()):
                return "outside_iex_quote_window"
            return self._authorization_problem(symbol)
        return None

    # ----- orders -------------------------------------------------------
    async def place_limit(
        self,
        *,
        symbol: str,
        side: str,
        qty: Decimal,
        price: Decimal,
        client_order_id: str,
        confirm: bool,
        strategy: str | None = None,
        plan_session: str | None = None,
        resting_target: bool = False,
    ) -> FillEvidence:
        del strategy  # this venue takes its attribution from the journal
        require_enabled()
        if confirm is not True:
            raise PreDispatchRefusal("confirm=True required")
        if qty != qty.to_integral_value():
            raise PreDispatchRefusal("whole shares required")
        tif = time_in_force_for(client_order_id)
        if plan_session is not None:
            if us_session(self._clock()) != plan_session:
                raise PreDispatchRefusal("US plan session changed")
            tif = "gtc" if resting_target and plan_session == SESSION_REGULAR else "day"
        extended: bool | None = None
        if tif == "day":
            # quote-driven (entry, stop): the session must still be the quote's own
            now = self._clock()
            session = us_session(now)
            if session is None:
                raise PreDispatchRefusal("us session closed")
            if not resting_target:
                if not _in_quote_window(now):
                    raise PreDispatchRefusal("outside the IEX quote window")
                problem = self._authorization_problem(
                    symbol, check_age=plan_session is not None
                )
                if problem is not None:
                    raise PreDispatchRefusal(problem)
            extended = True if session != SESSION_REGULAR else None
        request = OrderRequest(
            symbol=symbol,
            qty=qty,
            side=side,
            type="limit",
            time_in_force=tif,
            limit_price=price,
            client_order_id=client_order_id,
            extended_hours=extended,
        )
        order = await self.service.submit_order(request)
        return await self._with_fills(
            order,
            _order_evidence(
                order,
                symbol=symbol,
                side=side,
                qty=qty,
                price=price,
                cid=client_order_id,
                tif=tif,
            ),
        )

    async def evidence(
        self,
        *,
        symbol: str,
        side: str,
        qty: Decimal,
        price: Decimal,
        client_order_id: str,
        tif: str | None = None,
    ) -> FillEvidence:
        order = await self.service.get_order_by_client_order_id(
            client_order_id, report_not_found=True
        )
        if order is None:
            # Only an exact HTTP 404 proves absence; an empty answer proves nothing.
            raise AlpacaPaperRequestError("order lookup returned no order")
        return await self._with_fills(
            order,
            _order_evidence(
                order,
                symbol=symbol,
                side=side,
                qty=qty,
                price=price,
                cid=client_order_id,
                tif=tif,
            ),
        )

    async def _with_fills(self, order: Order, evidence: FillEvidence) -> FillEvidence:
        """A reported fill counts only when the FILL activities add up to it."""
        if not evidence.filled_qty:
            return evidence
        if order.submitted_at is None:
            raise ValueError("filled order without submission time")
        fills = await self.broker.fills_for_order(order)
        total = Decimal(0)
        for fill in fills:
            if fill.order_id != order.id or fill.qty is None or fill.qty <= 0:
                raise ValueError("fill attribution mismatch")
            total += fill.qty
        if total != evidence.filled_qty:
            raise ValueError("fill coverage incomplete")
        return AlpacaFillEvidence(
            evidence.broker_order_id,
            evidence.status,
            evidence.filled_qty,
            evidence.price,
            evidence.terminal,
            activities=tuple(fills),
        )

    async def cancel(self, *, symbol: str, client_order_id: str, confirm: bool) -> None:
        require_enabled()
        if confirm is not True:
            raise PreDispatchRefusal("confirm=True required")
        order = await self.service.get_order_by_client_order_id(
            client_order_id, report_not_found=True
        )
        if order is None or order.symbol != symbol:
            raise AlpacaPaperRequestError("order lookup returned no matching order")
        try:
            await self.service.cancel_order(order.id)
        except AlpacaPaperRequestError as exc:
            if exc.status_code not in CANCEL_BENIGN_STATUS:
                raise
            # Already finished: the evidence query that follows decides.

    async def confirm_absence(
        self, order: Any, *, window_start: datetime, other_order_ids: frozenset[str]
    ) -> bool:
        """The exact client-order-id lookup answered 404 (the caller proved it)."""
        return True

    async def aclose(self) -> None:
        await self.data.aclose()


def account_ref_of(account_id: str) -> str:
    """Same journal account reference the ROB-1474 US paper strategy uses."""
    return "alpaca_paper:" + hashlib.sha256(account_id.encode()).hexdigest()[:24]


async def build_alpaca_paper_adapter(
    *, confirm: bool, read_only: bool
) -> AlpacaPaperLimitAdapter:
    """Gated adapter: paper URL, expected suffixes and the US paper env gates apply.

    The env gates are required for a dry run too (like the first venue) and
    run, with the exact paper URL and expected account suffixes, before any
    network access.
    """
    require_enabled()
    broker = UsPaperBroker(read_only=read_only)
    account = await broker.service.get_account()
    if account.status != "ACTIVE" or (
        confirm
        and (
            not PERMISSION_FIELDS <= account.model_fields_set
            or account.trading_blocked
            or account.account_blocked
        )
    ):
        raise PreDispatchRefusal("paper account is not active for trading")
    settings = AlpacaPaperSettings.from_app_settings(profile="default")
    data = httpx.AsyncClient(
        base_url=DATA_BASE_URL,
        headers={
            "APCA-API-KEY-ID": settings.api_key,
            "APCA-API-SECRET-KEY": settings.api_secret,
        },
        timeout=10.0,
        follow_redirects=False,
    )
    return AlpacaPaperLimitAdapter(broker, data, account_ref=account_ref_of(account.id))


__all__ = [
    "AlpacaPaperLimitAdapter",
    "PreDispatchRefusal",
    "UsVenueRules",
    "account_ref_of",
    "build_alpaca_paper_adapter",
    "us_session",
    "us_tick",
]
