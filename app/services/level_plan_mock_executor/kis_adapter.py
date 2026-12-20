"""KIS official-mock (paper) KRX regular-session venue adapter (hk 8411).

Third implementation of ``VenueAdapter`` behind the unchanged decision core.
This venue executes the KR plan set of the KIS mock account:

* **session** — KRX regular only (09:00-15:30 KST on an XKRX session day, the
  calendar's own bounds). Pre-market, NXT and the after-market are never quoted
  and never start an entry or a stop; expiry and supersede cancels still run
  because they need no quote. The book read is ``inquire_orderbook`` on the mock
  host with ``FID_COND_MRKT_DIV_CODE='J'`` (KRX) — never SOR/NXT — and its
  broker timestamp is the quote's observed time, so an old book looks old.
* **orders** — whole-share DAY limit orders, sent only through the existing
  kis_mock order service (``order_execution._place_order_impl(is_mock=True)``).
  That service commits the hard-rule-7 attribution signal row before the broker
  POST and reserves the send intent; ``strategy`` is
  ``level_plan.<rule_version>[.<arm>]`` (the journal's own strategy id), never a
  placeholder.
* **evidence** — the mock order ledger binds the client order id to an order
  number and KST trading day. In-effect execution rows give a duplicate-safe
  fill floor. The exact KIS mock daily-order row can prove cumulative fills
  and closure. A prior-day order needs positive terminal evidence from that
  row. While the history is empty the complete balance can prove a fill (buy
  and sell). A leg two or more sessions old with no history row and no balance
  change is closed unfilled (``stale_no_evidence``). Otherwise a missing proof
  leaves the leg unresolved; no leg is ever resent.
* **cancels** — the existing kis_mock cancel service, addressed by the ledger's
  own broker order number.

The KIS client, the order service and the database reads are imported inside
functions: importing this module (and therefore the executor) must not load the
broker or MCP stack. The static boundary test pins that.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

from app.mcp_server.tick_size import get_tick_size_kr
from app.services.level_plan_mock_executor.adapter import VenueRules
from app.services.level_plan_mock_executor.constants import (
    ABORT_STATUS_CODES,
    LOCKED_LIMITS,
    VENUE_KIS_MOCK,
)
from app.services.level_plan_mock_executor.core import TERMINAL
from app.services.level_plan_mock_executor.journal import (
    is_executor_leg,
    leg_of_client_order_id,
)
from app.services.level_plans import trigger_rules
from app.services.market_events.session_calendar import (
    previous_trading_session,
    regular_session_bounds,
)
from app.services.mock_strategy.crypto_brokers import FillEvidence
from app.services.mock_strategy.crypto_orders import MarketRules, positive
from app.services.mock_strategy.us_broker import PreDispatchRefusal

logger = logging.getLogger(__name__)

KST = ZoneInfo("Asia/Seoul")
VENUE_LABEL = "KRX"
SESSION_REGULAR = "krx_regular"
#: The mock host serves the KRX orderbook under this market division code. SOR
#: ("UN") and NXT ("NX") are deliberately not read here: this venue is KRX only.
KRX_MARKET_CODE = "J"
#: A quote authorizes a buy only while its exchange timestamp is this fresh. It is
#: the ceiling ``core.quote_problem`` applies to the plan's ``max_quote_age_seconds``,
#: so the decision step and the send check judge one rule (hk 8683).
QUOTE_MAX_AGE = timedelta(seconds=trigger_rules.QUOTE_MAX_AGE_SECONDS)
#: The broker stamps the book to the second; a stamp ahead of our clock stops.
BOOK_CLOCK_SKEW = timedelta(seconds=2)
#: Leg-meta ``evidence_basis`` of a prior-day order closed by inference (hk 8684).
PRIOR_DAY_INFERENCE_BASIS = "prior_day_day_order_inference"
#: Leg-meta ``evidence_basis`` of a fill proven by the complete account balance
#: while the VTS daily history is empty (hk 8682): a buy by the broker's daily buy
#: quantity, a sell by the decrease of the executor's own proven position.
BALANCE_PROOF_BASIS = "balance_inference"
#: Leg-meta ``evidence_basis``/``broker_status`` of a leg closed unfilled because
#: two or more later XKRX sessions left no broker trace of it (hk 8682).
STALE_BASIS = "stale_no_evidence"
STALE_STATUS = "STALE_NO_EVIDENCE"
#: Leg-meta keys of the complete balance recorded before a sell's POST (hk 9179):
#: the symbol's holding, that the read was complete, and when it was read.
PRE_SEND_HOLD_KEY = "pre_send_hold_qty"
PRE_SEND_COMPLETE_KEY = "pre_send_balance_complete"
PRE_SEND_AT_KEY = "pre_send_balance_at"
#: Status of an order known only from its pre-send signal row: it may be in flight.
SIGNAL_ONLY = "signal_only"
#: A journal row of these statuses can no longer change the account's holding.
_SETTLED = TERMINAL | {"planned"}
#: Journal statuses of a sent leg whose fill is still open (hk 9179 cleanup).
UNRESOLVED_STATUSES = frozenset(
    {"sending", "uncertain", "accepted", "partially_filled"}
)
#: ``since`` that covers every mock order of a symbol.
_ALL_ORDERS_SINCE = date(2000, 1, 1)
_MSG_CODE = re.compile(r"[A-Z0-9]{1,16}")
#: ``free_balance`` sentinel: the account's KRW orderable cash.
CASH_KRW = "cash:KRW"

#: Closed place-path error codes that are raised before any broker send (the
#: attribution and reservation gates run first in ``_place_order_impl``).
PRE_SEND_REFUSALS = frozenset(
    {
        "attribution_required",
        "placeholder_strategy",
        "signal_record_unavailable",
        "send_intent_unavailable",
    }
)


class KisMockOrderNotFound(LookupError):
    """The mock ledger has no row for this client order id (no proven order)."""


class KisMockPreDispatchRefusal(PreDispatchRefusal):
    """A proven no-POST refusal that keeps the order service's own reason."""

    def __init__(self, code: str, detail: str | None = None):
        super().__init__(code)
        self.detail = detail


def refusal_detail(result: dict[str, Any]) -> str | None:
    """The order service's reason of a refused place (closed codes, else error head)."""
    codes = result.get("reason_codes")
    if isinstance(codes, (list, tuple)) and codes:
        return ",".join(str(code) for code in codes)[:120]
    error = result.get("error")
    return str(error)[:120] if error else None


class KisMockEvidencePending(RuntimeError):
    """The place call returned without a provable outcome; never resent."""


class KisMockFinalFillUnproven(RuntimeError):
    """An ended or prior-day order lacks exact final broker evidence."""


class KisMockQuoteRefused(ValueError):
    """The KRX book cannot be a quote right now (session, staleness, shape)."""


@dataclass(frozen=True, slots=True)
class KisBook:
    best_bid: Decimal | None
    best_ask: Decimal | None
    book_at: datetime | None
    problem: str | None


@dataclass(frozen=True, slots=True)
class MockOrderRow:
    """The one mock order ledger row of a leg, as evidence."""

    broker_order_id: str
    status: str
    lifecycle_state: str
    side: str
    quantity: Decimal
    price: Decimal
    trade_day: date
    #: ``last_reconcile_detail.broker_cancel_confirmed``: a soft cancel is False
    #: (the broker order may still be resting) and never closes the leg.
    broker_cancel_confirmed: bool = False
    #: ``holdings_baseline_qty``: the holding the order service read before the
    #: POST; ``None`` when that best-effort read failed.
    baseline_qty: Decimal | None = None


@dataclass(frozen=True, slots=True)
class BalanceLine:
    """One symbol of the complete mock balance read (``inquire-balance``)."""

    held_qty: Decimal
    avg_price: Decimal | None
    today_buy_qty: Decimal | None  # thdt_buyqty
    prior_buy_qty: Decimal | None  # bfdy_buy_qty
    today_sell_qty: Decimal | None = None  # thdt_sll_qty
    prior_sell_qty: Decimal | None = None  # bfdy_sll_qty


@dataclass(frozen=True, slots=True)
class BalanceView:
    complete: bool
    lines: Mapping[str, BalanceLine]


@dataclass(frozen=True, slots=True)
class SymbolOrder:
    """A mock ledger order of the same symbol (any leg, any strategy)."""

    order_no: str
    side: str
    status: str
    trade_day: date
    correlation_id: str = ""


def merge_order_view(
    ledger: Iterable[SymbolOrder], signals: Iterable[SymbolOrder]
) -> list[SymbolOrder]:
    """Ledger orders plus the signals that have no ledger row (yet).

    The signal row is committed before the broker POST and the ledger row only
    after the answer, so an in-flight or unanswered send shows up as a signal.
    """
    orders = list(ledger)
    known = {order.correlation_id for order in orders if order.correlation_id}
    return orders + [s for s in signals if s.correlation_id not in known]


def _control_status(exc: BaseException) -> bool:
    """Whether ``exc`` carries a status that must stop the whole run."""
    response = getattr(exc, "response", None)
    code = getattr(response, "status_code", None) or getattr(exc, "status_code", None)
    return code in ABORT_STATUS_CODES


@dataclass(frozen=True, slots=True)
class PreSendBalance:
    """The holding a complete balance showed before a sell was sent (hk 9179).

    ``hold``/``read_at`` are ``None`` when the journaled record is unusable: the
    leg then has a record, so the weaker position rule must not stand in for it.
    """

    hold: Decimal | None
    read_at: datetime | None

    @property
    def day(self) -> date | None:
        return None if self.read_at is None else self.read_at.astimezone(KST).date()

    def meta(self) -> dict[str, str]:
        assert self.hold is not None and self.read_at is not None
        return {
            PRE_SEND_HOLD_KEY: str(self.hold),
            PRE_SEND_COMPLETE_KEY: "true",
            PRE_SEND_AT_KEY: self.read_at.isoformat(),
        }


def pre_send_record(meta: Mapping[str, Any]) -> PreSendBalance | None:
    """The leg's pre-send record; ``None`` when the leg never had one."""
    if PRE_SEND_HOLD_KEY not in meta:
        return None
    unusable = PreSendBalance(None, None)
    hold = _decimal(meta.get(PRE_SEND_HOLD_KEY))
    if hold is None or str(meta.get(PRE_SEND_COMPLETE_KEY)) != "true":
        return unusable
    try:
        read_at = datetime.fromisoformat(str(meta.get(PRE_SEND_AT_KEY)))
    except ValueError:
        return unusable
    return unusable if read_at.utcoffset() is None else PreSendBalance(hold, read_at)


@dataclass(frozen=True, slots=True)
class SellJudgement:
    """The cleanup verdict of one unresolved sell (hk 9179): proof or refusal."""

    client_order_id: str
    #: Closed refusal reason; ``None`` when ``evidence`` is set.
    refusal: str | None
    evidence: FillEvidence | None
    #: What was read, for the operator; holds no account identity or raw payload.
    facts: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class JournalLeg:
    """One executor journal row, as the balance proofs need it."""

    client_order_id: str
    symbol: str
    side: str
    status: str
    #: Broker order number without leading zeros; empty when none is bound.
    order_no: str
    filled: Decimal
    received: Decimal
    #: KST day the send was claimed (legacy rows: the day the leg was recorded).
    sent_day: date | None
    pre_send: PreSendBalance | None = None
    #: ``entry``/``target``/``stop`` and the ``(arm, plan version)`` it belongs to.
    kind: str = ""
    episode: tuple[object, object] = (None, None)


def journal_leg(row: Any) -> JournalLeg:
    meta = row.meta
    filled = Decimal(meta.get("filled_qty", "0"))
    net = meta.get("net_qty")
    stamp = (
        meta.get("claimed_at")
        or meta.get("entry_claimed_at")
        or meta.get("recorded_at")
    )
    return JournalLeg(
        client_order_id=row.client_order_id,
        symbol=row.symbol,
        side=row.side,
        status=row.status,
        order_no=str(row.broker_order_id or "").strip().lstrip("0"),
        filled=filled,
        received=filled if net is None else Decimal(net),
        sent_day=datetime.fromisoformat(stamp).astimezone(KST).date()
        if stamp
        else None,
        pre_send=pre_send_record(meta),
        kind=str(meta.get("leg") or ""),
        episode=(meta.get("arm"), meta.get("plan_version")),
    )


class DailyHistory(list):
    """Daily-order rows plus the response's ``msg_cd``."""

    def __init__(self, rows: Iterable[dict[str, Any]] = (), msg_cd: object = None):
        super().__init__(rows)
        self.msg_cd = msg_cd


def read_record(
    msg_cd: object, rows: int | None, complete: bool, reason: str
) -> dict[str, object]:
    """Closed leg-meta record of one daily-history read; never a raw payload."""
    code = str(msg_cd or "").strip()
    return {
        "msg_cd": code if _MSG_CODE.fullmatch(code) else None,
        "rows": rows,
        "complete": complete,
        "reason": reason,
    }


def _decimal(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return parsed if parsed.is_finite() else None


def _blank(value: object) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _levels(
    output: dict[str, Any], prefix: str
) -> tuple[list[tuple[Decimal, Decimal]], bool]:
    """Resting levels and whether any occupied level is malformed.

    The same rule as the mandate quote reader: an unoccupied level (blank or
    zero price *and* quantity) is skipped, any other level must carry a positive
    price and a non-negative quantity, and a bad level fails the whole book
    closed — skipping it would promote a deeper level to "best".
    """
    levels: list[tuple[Decimal, Decimal]] = []
    for index in range(1, 11):
        raw_price = output.get(f"{prefix}p{index}")
        raw_quantity = output.get(f"{prefix}p_rsqn{index}")
        if raw_quantity is None:
            raw_quantity = output.get(f"{prefix}p{index}_rsqn")
        price = _decimal(raw_price)
        quantity = _decimal(raw_quantity)
        price_empty = _blank(raw_price) or price == 0
        quantity_empty = _blank(raw_quantity) or quantity == 0
        if price_empty and quantity_empty:
            continue
        if price is None or price <= 0:
            return levels, True
        if quantity is None or quantity < 0:
            return levels, True
        if quantity == 0:
            continue
        levels.append((price, quantity))
    return levels, False


def book_time(
    time_text: object, date_text: object, received_at: datetime
) -> datetime | None:
    """The broker's own book time as an aware KST datetime, or ``None``.

    Without a broker date the date is the response's KST date, or the day before
    when that would put the stamp ahead of the response. A stamp more than
    ``BOOK_CLOCK_SKEW`` ahead of the response, or one that does not parse, is
    unverifiable and has no book time.
    """
    if _blank(time_text) or received_at.utcoffset() is None:
        return None
    try:
        stamp = datetime.strptime(str(time_text).strip(), "%H%M%S").time()
        day: date | None = (
            datetime.strptime(str(date_text).strip(), "%Y%m%d").date()
            if not _blank(date_text)
            else None
        )
    except ValueError:
        return None
    received_kst = received_at.astimezone(KST)
    candidate = datetime.combine(day or received_kst.date(), stamp, tzinfo=KST)
    if day is None and candidate > received_kst + BOOK_CLOCK_SKEW:
        candidate -= timedelta(days=1)
    return None if candidate > received_kst + BOOK_CLOCK_SKEW else candidate


def parse_kis_book(
    output1: dict[str, Any],
    received_at: datetime,
    output2: dict[str, Any] | None = None,
) -> KisBook:
    """Best bid/ask and the broker book time of one KRX orderbook reply.

    The broker date can live in either output block (``inquire_orderbook_snapshot``
    returns both); a date found in ``output2`` is used before falling back to the
    response's own KST date, so a prior-day book is never re-dated to today.
    """
    book_date = output1.get("stck_bsop_date")
    if _blank(book_date) and isinstance(output2, dict):
        book_date = output2.get("stck_bsop_date")
    observed = book_time(output1.get("aspr_acpt_hour"), book_date, received_at)
    asks, ask_bad = _levels(output1, "ask")
    bids, bid_bad = _levels(output1, "bid")
    if ask_bad or bid_bad:
        return KisBook(None, None, observed, "invalid_level")
    best_ask = min((price for price, _ in asks), default=None)
    best_bid = max((price for price, _ in bids), default=None)
    if best_ask is None:
        return KisBook(best_bid, None, observed, "best_ask_missing")
    if best_bid is None:
        return KisBook(None, best_ask, observed, "best_bid_missing")
    if best_bid >= best_ask:
        return KisBook(best_bid, best_ask, observed, "crossed_book")
    if observed is None:
        return KisBook(best_bid, best_ask, None, "no_book_time")
    return KisBook(best_bid, best_ask, observed, None)


def krx_session(at: datetime) -> str | None:
    """``krx_regular`` inside the XKRX regular session, else ``None``."""
    if at.utcoffset() is None:
        raise ValueError("timezone-aware time required")
    local = at.astimezone(KST)
    bounds = regular_session_bounds("kr", local.date())
    if bounds is None:
        return None
    open_utc, close_utc = bounds
    return SESSION_REGULAR if open_utc <= at.astimezone(UTC) < close_utc else None


def kr_tick(price: Decimal, security_type: str | None) -> Decimal:
    """KRX tick at ``price`` (unknown classification keeps the stock table)."""
    return Decimal(get_tick_size_kr(float(price), security_type))


@dataclass(frozen=True, slots=True)
class KrxVenueRules(VenueRules):
    """KRX rules: one-share step, price-dependent tick from the KRX table."""

    security_type: str | None = None

    def price_down(self, price: Decimal) -> Decimal:
        return _snap_kr(price, self.security_type, ROUND_FLOOR)

    def price_up(self, price: Decimal) -> Decimal:
        return _snap_kr(price, self.security_type, ROUND_CEILING)


def _snap_kr(price: Decimal, security_type: str | None, rounding: str) -> Decimal:
    price = positive(price)
    tick = kr_tick(price, security_type)
    return positive((price / tick).to_integral_value(rounding=rounding) * tick)


def fill_lower_bound(
    rows: Iterable[tuple[Decimal, Decimal, str]],
) -> tuple[Decimal, Decimal | None]:
    """Duplicate-safe filled quantity of one order, from ``(qty, price, source)``.

    The same quantity rule as the E1 order-day fill floor:
    fillwire and the in-app monitor derive different ``fill_seq`` values for one
    execution (ROB-1379), so summing websocket rows can count a fill twice. A
    figure used to size a sell must never be too high, so this takes the largest
    single websocket notice (a repeated fill repeats a real one, it is never
    bigger) or the broker's cumulative row when one exists — never a sum. A test
    keeps it equal to the E1 helper.
    """
    booked: tuple[Decimal, Decimal] | None = None
    largest: tuple[Decimal, Decimal] | None = None
    for quantity, price, source in rows:
        candidate = (quantity, price)
        if source == "websocket":
            if largest is None or quantity > largest[0]:
                largest = candidate
        elif booked is None or quantity > booked[0]:
            booked = candidate
    chosen = max(
        (candidate for candidate in (booked, largest) if candidate is not None),
        key=lambda candidate: candidate[0],
        default=None,
    )
    if chosen is None or chosen[0] <= 0:
        return Decimal(0), None
    return chosen[0], chosen[1]


def build_reason(leg: str) -> str:
    return f"level_plan_mock:{leg}"


class KisMockLimitAdapter:
    """KRX DAY limit orders over the gated KIS mock order service."""

    venue = VENUE_KIS_MOCK
    quote_session = SESSION_REGULAR
    quote_venue = VENUE_LABEL
    #: The journal id carries the mock account reference, so another mock
    #: account can never derive, claim or resume this account's rows.
    bind_account_to_client_id = True
    #: Raised only before the POST boundary; the runner records it as a proven
    #: no-order outcome, never as an ambiguous send.
    pre_dispatch_refusal_types = (PreDispatchRefusal,)
    #: A same-day cancel is sent at most once per leg per KST day while the proven
    #: fill is unchanged; the runner journals the marker (hk 8684).
    cancel_once_per_day = True
    #: Per-order entry cap in KRW (see ``constants.LOCKED_LIMITS``).
    max_entry_notional = LOCKED_LIMITS["max_order_notional_krw"]

    def __init__(
        self,
        *,
        account_ref: str,
        read_book: Callable[[str], Awaitable[dict[str, Any]]],
        read_security_type: Callable[[str], Awaitable[str | None]],
        place: Callable[..., Awaitable[dict[str, Any]]],
        cancel: Callable[..., Awaitable[dict[str, Any]]],
        read_order: Callable[[str], Awaitable[MockOrderRow | None]],
        read_filled: Callable[
            [MockOrderRow], Awaitable[tuple[Decimal, Decimal | None, datetime | None]]
        ],
        gates: Callable[[], None],
        clock: Callable[[], datetime] | None = None,
        aclose: Callable[[], Awaitable[None]] | None = None,
        read_daily_order: Callable[[str, MockOrderRow], Awaitable[list[dict[str, Any]]]]
        | None = None,
        read_balance: Callable[[], Awaitable[BalanceView]] | None = None,
        read_symbol_orders: Callable[[str, date], Awaitable[list[SymbolOrder]]]
        | None = None,
    ):
        self.account_ref = account_ref
        self._read_book = read_book
        self._read_security_type = read_security_type
        self._place = place
        self._cancel = cancel
        self._read_order = read_order
        self._read_filled = read_filled
        self._gates = gates
        self._clock = clock or (lambda: datetime.now(UTC))
        self._aclose = aclose
        self._read_daily_order = read_daily_order
        self._read_balance = read_balance
        self._read_symbol_orders = read_symbol_orders
        #: symbol -> broker timestamp of the last quote that authorized a send.
        self._authorized: dict[str, datetime] = {}
        #: This account's executor journal as last handed over by the runner.
        self._journal: dict[str, JournalLeg] = {}
        #: client order id -> record of the last daily-history read for it.
        self._reads: dict[str, dict[str, object]] = {}
        self._read_errors: dict[str, str] = {}
        #: Balances read for a sell that is about to be claimed and sent.
        self._pre_send: dict[str, PreSendBalance] = {}

    def observe_journal(self, rows: Iterable[Any]) -> None:
        """Every journal row of this venue account (all arms, all versions)."""
        self._journal = {
            row.client_order_id: journal_leg(row)
            for row in rows
            if is_executor_leg(row)
        }

    def take_daily_read(self, client_order_id: str) -> dict[str, object] | None:
        return self._reads.pop(client_order_id, None)

    # ----- reads --------------------------------------------------------
    async def rules(self, symbol: str) -> VenueRules:
        one_share = MarketRules(
            step=Decimal(1), min_qty=Decimal(1), min_notional=Decimal(0)
        )
        return KrxVenueRules(
            one_share, Decimal(1), await self._read_security_type(symbol)
        )

    async def quote(self, symbol: str) -> trigger_rules.Quote:
        # A failed or unusable read must never leave an earlier authorization.
        self._authorized.pop(symbol, None)
        output1, output2 = await self._read_book(symbol)
        received = self._clock()
        book = parse_kis_book(output1, received, output2)
        if book.problem is not None:
            raise KisMockQuoteRefused(book.problem)
        assert book.book_at is not None
        if krx_session(book.book_at) != SESSION_REGULAR:
            raise KisMockQuoteRefused("krx_session_closed")
        age = received - book.book_at
        if timedelta(0) <= age <= QUOTE_MAX_AGE:
            self._authorized[symbol] = book.book_at
        return trigger_rules.Quote(
            session=SESSION_REGULAR,
            venue=VENUE_LABEL,
            observed_at=book.book_at,
            best_bid=book.best_bid,
            best_ask=book.best_ask,
            bid_depth=None,
        )

    async def free_balance(self, asset: str) -> Decimal:
        raise ValueError("only the order service reads KRW buying power")

    def _authorization_problem(self, symbol: str) -> str | None:
        observed = self._authorized.get(symbol)
        if observed is None:
            return "no_authorizing_quote"
        now = self._clock()
        if krx_session(now) != SESSION_REGULAR:
            return "session_changed_since_quote"
        if not timedelta(0) <= now - observed <= QUOTE_MAX_AGE:
            return "quote_authorization_expired"
        return None

    async def send_preflight(
        self, symbol: str, side: str, qty: Decimal, price: Decimal, client_order_id: str
    ) -> str | None:
        """Typed no-POST refusal reason; ``None`` when the order may be sent."""
        try:
            self._gates()
        except PreDispatchRefusal:
            return "kis_mock_gates_off"
        if krx_session(self._clock()) != SESSION_REGULAR:
            return "krx_session_closed"
        if side == "buy":
            # last: the reads above may take seconds, so judge the authorization
            # after them.
            problem = self._authorization_problem(symbol)
            if problem == "quote_authorization_expired":
                # The decision accepted this book when it was read; the reads since
                # only aged it. Judge the book as of now instead of refusing it.
                try:
                    await self.quote(symbol)
                except KisMockQuoteRefused:
                    return "quote_unavailable"
                problem = self._authorization_problem(symbol)
            return problem
        if side == "sell" and self._read_balance is not None:
            return await self._read_pre_send_balance(symbol, client_order_id)
        return None

    async def _read_pre_send_balance(
        self, symbol: str, client_order_id: str
    ) -> str | None:
        """The complete holding of ``symbol`` before a sell (hk 9179).

        Without it the sell's fill could never be proven, so it is not sent. A
        failed read raises and the runner refuses the send with its class name.
        """
        assert self._read_balance is not None
        self._pre_send.pop(client_order_id, None)
        view = await self._read_balance()
        if not view.complete:
            return "pre_send_balance_incomplete"
        line = view.lines.get(symbol)
        held = Decimal(0) if line is None else line.held_qty
        self._pre_send[client_order_id] = PreSendBalance(held, self._clock())
        return None

    def claim_meta(self, client_order_id: str) -> dict[str, str]:
        """Leg meta the send claim commits with it: a sell's pre-send balance."""
        record = self._pre_send.get(client_order_id)
        return {} if record is None else record.meta()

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
    ) -> FillEvidence:
        self._gates()
        if confirm is not True:
            raise PreDispatchRefusal("confirm=True required")
        if qty != qty.to_integral_value():
            raise PreDispatchRefusal("whole shares required")
        if not strategy or not strategy.startswith("level_plan."):
            raise PreDispatchRefusal("attribution strategy required")
        if krx_session(self._clock()) != SESSION_REGULAR:
            raise PreDispatchRefusal("krx_session_closed")
        if side == "buy":
            problem = self._authorization_problem(symbol)
            if problem is not None:
                raise PreDispatchRefusal(problem)
        leg = leg_of_client_order_id(client_order_id)

        checked_at: datetime | None = None

        async def pre_send_hook() -> None:
            nonlocal checked_at
            checked_at = await self._pre_send_hook(symbol, side, price, checked_at)

        result = await self._place(
            symbol=symbol,
            side=side,
            qty=qty,
            price=price,
            client_order_id=client_order_id,
            strategy=strategy,
            reason=build_reason(leg),
            pre_send_hook=pre_send_hook,
        )
        if not isinstance(result, dict):
            raise KisMockEvidencePending("place returned no result")
        if result.get("success") is False:
            code = str(result.get("error_code") or "")
            # ``not_created`` is the order service's own proof that no POST
            # created an order (a validation refusal or a provider rejection in
            # a non-5xx response). Only an ambiguous outcome stays uncertain.
            if (
                code in PRE_SEND_REFUSALS
                or result.get("_send_disposition") == "not_created"
            ):
                raise KisMockPreDispatchRefusal(
                    code or "place_not_created", refusal_detail(result)
                )
            raise KisMockEvidencePending(code or "place_failed")
        return await self.evidence(
            symbol=symbol,
            side=side,
            qty=qty,
            price=price,
            client_order_id=client_order_id,
        )

    async def _pre_send_hook(
        self, symbol: str, side: str, limit: Decimal, checked_at: datetime | None
    ) -> datetime | None:
        """Runs immediately before every broker POST attempt of the service."""
        from app.services.brokers.kis.pre_send import PreSendFreshnessError

        try:
            self._gates()
        except PreDispatchRefusal as exc:
            raise PreSendFreshnessError(("kis_mock_gates_off",)) from exc
        if krx_session(self._clock()) != SESSION_REGULAR:
            raise PreSendFreshnessError(("krx_session_closed",))
        if side != "buy":
            return None
        now = self._clock()
        # A book refresh uses the same mock gate. Reuse that fresh result when
        # the transport reruns the hook to acquire the next available permit.
        if checked_at is not None and timedelta(0) <= now - checked_at <= QUOTE_MAX_AGE:
            return checked_at
        try:
            book = await self.quote(symbol)
        except KisMockQuoteRefused as exc:
            raise PreSendFreshnessError(("quote_unavailable",)) from exc
        problem = self._authorization_problem(symbol)
        if problem is not None:
            raise PreSendFreshnessError((problem,))
        if book.best_ask is None or book.best_ask > limit:
            raise PreSendFreshnessError(("ask_above_limit",))
        return book.observed_at

    async def evidence(
        self,
        *,
        symbol: str,
        side: str,
        qty: Decimal,
        price: Decimal,
        client_order_id: str,
    ) -> FillEvidence:
        self._reads.pop(client_order_id, None)
        row = await self._read_order(client_order_id)
        if row is None:
            stale = await self._stale_unbound(symbol, side, qty, price, client_order_id)
            if stale is not None:
                return stale
            raise KisMockOrderNotFound(client_order_id)
        if row.side != side or row.quantity != qty or row.price != price:
            raise ValueError("broker order identity mismatch")
        if row.status == "rejected" and not row.broker_order_id:
            return FillEvidence(row.broker_order_id, "REJECTED", Decimal(0), None, True)
        filled, average, first_fill_at = await self._read_filled(row)
        journaled = self._journal.get(client_order_id)
        if journaled is not None and journaled.filled > filled:
            # Never report less than the journal already proved: a later read may
            # be unable to repeat a balance proof.
            filled, average, first_fill_at = journaled.filled, price, None
        if not filled.is_finite() or filled < 0 or filled > qty:
            raise ValueError("invalid broker fill quantity")
        prior_day = row.trade_day < self._clock().astimezone(KST).date()
        needs_final = prior_day or row.broker_cancel_confirmed
        if not prior_day and row.status == "rejected" and not filled:
            return FillEvidence(row.broker_order_id, "REJECTED", Decimal(0), None, True)
        if not prior_day and filled == qty:
            return FillEvidence(
                row.broker_order_id,
                "FILLED",
                filled,
                average,
                True,
                filled,
                first_fill_at=first_fill_at,
            )

        # Lifecycle flags indicate when a broker read may decide the leg. They
        # carry no final cumulative fill quantity of their own.
        if (
            needs_final
            or filled
            or row.lifecycle_state != "accepted"
            # a sell is provable from the balance only once it is journaled
            or (
                self._balance_proof_enabled
                and (side == "buy" or client_order_id in self._journal)
            )
        ):
            try:
                observed = await self._daily_fill(
                    symbol, row, filled, client_order_id, prior_day=prior_day
                )
            except Exception as exc:
                read = self._reads.get(client_order_id)
                if (
                    needs_final
                    or _control_status(exc)
                    or read is None
                    or read["reason"] != "read_failed"
                ):
                    raise
                # An optional same-day lookup: the order stays working evidence,
                # so its stop can still be judged and cancel it.
                self._swallow_read(client_order_id, exc)
                observed = None
            if observed is not None and (observed.terminal or not needs_final):
                return replace(
                    observed,
                    first_fill_at=first_fill_at
                    if observed.filled_qty == filled
                    else None,
                )
            # A read that showed no row for this order; a row that exists but
            # does not add up is never closed as stale.
            read = self._reads.get(client_order_id)
            if (
                needs_final
                and not filled
                and read is not None
                and read["reason"] in ("no_rows", "no_matching_row")
            ):
                stale = await self._stale_close(
                    symbol,
                    side,
                    row.trade_day,
                    row.broker_order_id,
                    client_order_id,
                )
                if stale is not None:
                    return stale
        if needs_final:
            raise KisMockFinalFillUnproven("missing final KIS mock order evidence")
        return FillEvidence(
            row.broker_order_id,
            "PARTIALLY_FILLED" if filled else "ACCEPTED",
            filled,
            average if filled else None,
            False,
            held_qty=filled,
        )

    async def _read_history(
        self, symbol: str, order: MockOrderRow, client_order_id: str
    ) -> list[dict[str, Any]]:
        """One complete daily-history read; a failed one is recorded and raised."""
        assert self._read_daily_order is not None
        try:
            rows = await self._read_daily_order(symbol, order)
        except Exception as exc:
            self._reads[client_order_id] = read_record(
                getattr(exc, "msg_cd", None), None, False, "read_failed"
            )
            raise
        self._reads[client_order_id] = read_record(
            getattr(rows, "msg_cd", None),
            len(rows),
            True,
            "no_matching_row" if rows else "no_rows",
        )
        return rows

    def _swallow_read(self, client_order_id: str, exc: BaseException) -> None:
        """A failed history read the pass survives is never silent."""
        error = type(exc).__name__
        logger.warning(
            "kis_mock daily history read failed, no proof: id=%s error=%s",
            client_order_id,
            error,
        )
        self._read_errors[client_order_id] = error

    def take_read_error(self, client_order_id: str) -> str | None:
        return self._read_errors.pop(client_order_id, None)

    def _read_reason(self, client_order_id: str, reason: str) -> None:
        self._reads[client_order_id]["reason"] = reason

    async def _daily_fill(
        self,
        symbol: str,
        order: MockOrderRow,
        floor: Decimal,
        client_order_id: str,
        *,
        prior_day: bool,
    ) -> FillEvidence | None:
        """Read exact cumulative execution and terminal evidence from one order."""
        order_no = order.broker_order_id.lstrip("0")
        if (
            self._read_daily_order is None
            or not order_no.isascii()
            or not order_no.isdecimal()
        ):
            return None
        self._gates()
        rows = await self._read_history(symbol, order, client_order_id)
        if not rows:
            # The VTS daily history answers "no records" for this account, even
            # for orders placed the same day (hk 8682). It proves nothing about
            # this order, so the complete balance is the only remaining broker
            # evidence.
            if order.side == "buy":
                return await self._balance_fill(
                    symbol, order, floor, client_order_id, prior_day=prior_day
                )
            return await self._balance_sell_fill(
                symbol, order, floor, client_order_id, prior_day=prior_day
            )
        day = order.trade_day.strftime("%Y%m%d")
        matched = [
            row for row in rows if str(row.get("odno", "")).lstrip("0") == order_no
        ]
        # Complete pagination may repeat the same history row across pages.
        if not matched:
            return None
        if any(row != matched[0] for row in matched[1:]):
            self._read_reason(client_order_id, "ambiguous_rows")
            return None
        row = matched[0]
        self._read_reason(client_order_id, "identity_mismatch")
        if (
            row.get("ord_dt") != day
            or row.get("pdno") != symbol
            or row.get("sll_buy_dvsn_cd") != ("02" if order.side == "buy" else "01")
            or _decimal(row.get("ord_qty")) != order.quantity
            or _decimal(row.get("ord_unpr")) != order.price
        ):
            return None
        self._read_reason(client_order_id, "matched")

        filled = _decimal(row.get("tot_ccld_qty"))
        if (
            filled is None
            or not 0 <= filled <= order.quantity
            or filled != filled.to_integral_value()
        ):
            return None
        if filled < floor:
            raise KisMockFinalFillUnproven("broker cumulative fill below ledger floor")
        average = None
        if filled:
            average = _decimal(row.get("avg_prvs"))
            if average is None or average <= 0:
                amount = _decimal(row.get("tot_ccld_amt"))
                if amount is None or amount <= 0:
                    return None
                average = amount / filled

        unfilled = order.quantity - filled
        raw_remaining = row.get("rmn_qty")
        remaining = _decimal(raw_remaining)
        if remaining is None and not _blank(raw_remaining):
            return None
        if remaining is not None and (
            not 0 <= remaining <= unfilled or remaining != remaining.to_integral_value()
        ):
            return None
        cancel_flag = row.get("cncl_yn")
        canceled = _decimal(row.get("cncl_cfrm_qty"))
        rejected = _decimal(row.get("rjct_qty"))
        canceled_remainder = (
            cancel_flag == "Y"
            and canceled == unfilled
            and (rejected == 0 or _blank(row.get("rjct_qty")))
        )
        expired_remainder = (
            prior_day
            and cancel_flag == "N"
            and rejected == unfilled
            and (canceled == 0 or _blank(row.get("cncl_cfrm_qty")))
        )
        terminal = remaining == 0 or canceled_remainder or expired_remainder
        basis: str | None = None
        if (
            not terminal
            and prior_day
            and cancel_flag != "Y"
            and (canceled is None or canceled == 0)
            and (rejected is None or rejected == 0)
        ):
            # hk 8684: a KRX DAY order cannot outlive its session. The complete
            # daily read matched this order exactly (date, number, symbol, side,
            # quantity, price) and its cumulative fill is integral and not below
            # the ledger floor, so on a later trading day the unfilled rest is
            # expired. This is an inference, not a broker statement: the VTS
            # history carries no terminal marker for such an order.
            terminal = True
            basis = PRIOR_DAY_INFERENCE_BASIS
        if terminal:
            if filled == order.quantity:
                status = "FILLED"
            else:
                status = "EXPIRED" if basis else "CANCELED"
        else:
            status = "PARTIALLY_FILLED" if filled else "ACCEPTED"
        return FillEvidence(
            order.broker_order_id,
            status,
            filled,
            average,
            terminal,
            held_qty=filled,
            basis=basis,
        )

    @property
    def _balance_proof_enabled(self) -> bool:
        return (
            self._read_daily_order is not None
            and self._read_balance is not None
            and self._read_symbol_orders is not None
        )

    async def _balance_fill(
        self,
        symbol: str,
        order: MockOrderRow,
        floor: Decimal,
        client_order_id: str,
        *,
        prior_day: bool,
    ) -> FillEvidence | None:
        """Buy fill proven by the complete balance when the daily history is empty.

        Valid only when this is the symbol's one non-rejected ledger order of its
        trade day, no opposite-side order exists since, and the order day is today
        (``thdt_buyqty``) or the previous XKRX session (``bfdy_buy_qty``). The
        day's bought quantity can then only come from this order. Anything else,
        and any failed read, is unproven (``None``).
        """
        if (
            not self._balance_proof_enabled
            or order.side != "buy"
            or not order.broker_order_id
        ):
            return None
        order_no = order.broker_order_id.lstrip("0")
        today = self._opened_session_day()
        if today is None:
            return None
        if order.trade_day == today:
            field = "today_buy_qty"
        elif order.trade_day == previous_trading_session("kr", today):
            field = "prior_buy_qty"
        else:
            return None
        facts = await self._holding_facts(symbol, order.trade_day, client_order_id)
        if facts is None:
            return None
        live, view = facts
        same = [
            item
            for item in live
            if item.side == "buy" and item.trade_day == order.trade_day
        ]
        if (
            len(same) != 1
            or same[0].order_no.lstrip("0") != order_no
            or any(item.side != "buy" for item in live)
        ):
            return None
        line = view.lines.get(symbol)
        if line is None:
            # No position and no sell order since: nothing was ever bought.
            if prior_day:
                filled = Decimal(0)
            else:
                return None
        else:
            bought = getattr(line, field)
            if (
                bought is None
                or not 0 <= bought <= order.quantity
                or bought != bought.to_integral_value()
            ):
                return None
            filled = bought
        if filled < floor:
            raise KisMockFinalFillUnproven("broker cumulative fill below ledger floor")
        average: Decimal | None = None
        if filled:
            assert line is not None
            # A position equal to this fill has no earlier shares in its average.
            average = (
                line.avg_price
                if line.held_qty == filled and line.avg_price and line.avg_price > 0
                else order.price
            )
        terminal = prior_day or filled == order.quantity
        if filled == order.quantity:
            status = "FILLED"
        elif prior_day:
            status = "EXPIRED"
        else:
            status = "PARTIALLY_FILLED" if filled else "ACCEPTED"
        if not terminal and not filled:
            return None
        return FillEvidence(
            order.broker_order_id,
            status,
            filled,
            average,
            terminal,
            held_qty=filled,
            basis=BALANCE_PROOF_BASIS,
        )

    def _opened_session_day(self) -> date | None:
        """Today (KST) once its regular session has opened, else ``None``.

        The balance's "today"/"previous day" columns follow the KRX business day.
        Only inside a trading session that has already opened is that day the
        calendar day; before the open (or on a holiday) the roll is not verified.
        """
        now = self._clock()
        today = now.astimezone(KST).date()
        bounds = regular_session_bounds("kr", today)
        if bounds is None or now.astimezone(UTC) < bounds[0]:
            return None
        return today

    async def _holding_facts(
        self, symbol: str, since: date, client_order_id: str
    ) -> tuple[list[SymbolOrder], BalanceView] | None:
        """The complete balance, then the order view that covers it.

        The orders are read **after** the balance: any order the balance can
        reflect had committed its signal row before that read. Signals of this
        leg and of settled journal legs are already accounted for and dropped.
        """
        assert self._read_symbol_orders is not None and self._read_balance is not None
        try:
            view = await self._read_balance()
            orders = await self._read_symbol_orders(symbol, since)
        except Exception as exc:
            if _control_status(exc):
                raise
            return None  # an unreadable view is simply no proof
        if not view.complete:
            return None
        closed = {client_order_id} | {
            leg.client_order_id
            for leg in self._journal.values()
            if leg.symbol == symbol and leg.status in _SETTLED
        }
        return [
            item
            for item in orders
            if item.status != "rejected"
            and not (item.status == SIGNAL_ONLY and item.correlation_id in closed)
        ], view

    def _other_legs(self, symbol: str, client_order_id: str) -> list[JournalLeg]:
        return [
            leg
            for leg in self._journal.values()
            if leg.symbol == symbol and leg.client_order_id != client_order_id
        ]

    @staticmethod
    def _proven_position(legs: list[JournalLeg]) -> Decimal:
        """Journal-proven buys less proven sells."""
        return sum(
            (leg.received if leg.side == "buy" else -leg.filled for leg in legs),
            Decimal(0),
        )

    @staticmethod
    def _accounted(legs: list[JournalLeg]) -> set[tuple[str, str, date | None]]:
        """``(order number, side, send day)`` of the settled journal legs.

        KIS order numbers are reused across dates, so the day is part of the key.
        """
        return {
            (leg.order_no, leg.side, leg.sent_day)
            for leg in legs
            if leg.order_no and leg.status in _SETTLED
        }

    async def _balance_sell_fill(
        self,
        symbol: str,
        order: MockOrderRow,
        floor: Decimal,
        client_order_id: str,
        *,
        prior_day: bool,
    ) -> FillEvidence | None:
        """Sell fill proven by the complete balance when the daily history is empty.

        A leg with a pre-send record (hk 9179) is judged by that record alone; a
        leg without one by the executor's proven position (hk 8682). The order
        day must be today or the previous XKRX session, judged inside an opened
        session. Anything else, and any failed read, is unproven (``None``).
        """
        if (
            not self._balance_proof_enabled
            or order.side != "sell"
            or not order.broker_order_id
            or client_order_id not in self._journal
        ):
            return None
        today = self._opened_session_day()
        if today is None or order.trade_day not in (
            today,
            previous_trading_session("kr", today),
        ):
            return None
        record = self._journal[client_order_id].pre_send or self._pre_send.get(
            client_order_id
        )
        if record is None:
            filled = await self._position_sell_fill(
                symbol, order, client_order_id, today=today
            )
        else:
            filled = await self._recorded_sell_fill(
                symbol, order, record, client_order_id, today=today
            )
        if (
            filled is None
            or not 0 <= filled <= order.quantity
            or filled != filled.to_integral_value()
        ):
            return None
        if filled < floor:
            raise KisMockFinalFillUnproven("broker cumulative fill below ledger floor")
        terminal = prior_day or filled == order.quantity
        if filled == order.quantity:
            status = "FILLED"
        elif prior_day:
            status = "EXPIRED"
        else:
            status = "PARTIALLY_FILLED" if filled else "ACCEPTED"
        if not terminal and not filled:
            return None
        # The balance states no sale price; the limit is the worst a sell gets.
        return FillEvidence(
            order.broker_order_id,
            status,
            filled,
            order.price if filled else None,
            terminal,
            held_qty=filled,
            basis=BALANCE_PROOF_BASIS,
        )

    async def _recorded_sell_fill(
        self,
        symbol: str,
        order: MockOrderRow,
        record: PreSendBalance,
        client_order_id: str,
        *,
        today: date,
    ) -> Decimal | None:
        """Sold quantity as the drop from the holding recorded before the send.

        This must be the symbol's one non-rejected ledger sell of its day, with
        no order on a later day, and the ledger's baseline, when present, must
        agree with the record. A remaining holding also needs the broker's own
        sold quantity of that day to equal the drop. A holding of zero has no
        balance line, so only a recorded holding equal to the order explains it.
        """
        if record.hold is None or record.day != order.trade_day:
            return None
        if order.baseline_qty not in (None, record.hold):
            return None  # the two reads before the POST disagree
        facts = await self._holding_facts(symbol, order.trade_day, client_order_id)
        if facts is None:
            return None
        live, view = facts
        sells = [item.order_no.lstrip("0") for item in live if item.side == "sell"]
        if sells != [order.broker_order_id.lstrip("0")] or any(
            item.trade_day != order.trade_day for item in live
        ):
            return None
        line = view.lines.get(symbol)
        if line is None:
            return order.quantity if record.hold == order.quantity else None
        filled = record.hold - line.held_qty
        sold = line.today_sell_qty if order.trade_day == today else line.prior_sell_qty
        return filled if sold == filled else None

    async def _position_sell_fill(
        self, symbol: str, order: MockOrderRow, client_order_id: str, *, today: date
    ) -> Decimal | None:
        """Sold quantity as the decrease of the executor's own proven position.

        Valid only when nothing else could have moved the holding: every other
        journal leg of the symbol is settled, this is the one non-rejected ledger
        sell of its day, and every other ledger order since that day is a settled
        journal leg of the same day.
        """
        others = self._other_legs(symbol, client_order_id)
        if any(leg.status not in _SETTLED for leg in others):
            return None
        facts = await self._holding_facts(symbol, order.trade_day, client_order_id)
        if facts is None:
            return None
        live, view = facts
        this = (order.broker_order_id.lstrip("0"), "sell", order.trade_day)
        keys = [(item.order_no.lstrip("0"), item.side, item.trade_day) for item in live]
        if (
            [
                key
                for key, item in zip(keys, live, strict=True)
                if item.side == "sell" and item.trade_day == order.trade_day
            ]
            != [this]
            or any(item.trade_day != order.trade_day for item in live)
            or any(key != this and key not in self._accounted(others) for key in keys)
        ):
            return None
        line = view.lines.get(symbol)
        held = line.held_qty if line is not None else Decimal(0)
        filled = self._proven_position(others) - held
        if line is not None:
            # A remaining holding may include shares the executor never proved
            # (older orders of other strategies), which would understate the
            # decrease. Only the broker's own sold quantity of that day, equal to
            # it, makes the figure exact.
            sold = (
                line.today_sell_qty if order.trade_day == today else line.prior_sell_qty
            )
            if sold != filled:
                return None
        return filled

    async def judge_unresolved_sell(
        self, client_order_id: str, *, qty: Decimal, price: Decimal
    ) -> SellJudgement:
        """Cleanup verdict of one stuck sell; reads only, never sends (hk 9179).

        Sources are the journal (``observe_journal``), the mock order ledger and
        one complete balance. The order day must be over, so the DAY order can no
        longer fill, and this must be the symbol's one non-rejected sell since.
        The holding before the send is the leg's record, else the order
        ledger's baseline; when both exist they must agree. ``filled`` needs a
        zero holding and a pre-send (or proven) holding equal to the order.
        ``unfilled`` needs a holding still equal to the one before the send and
        to the proven position, and no order of the symbol outside this
        executor's settled legs. The previous session also needs a sold column
        of zero; an older order has none, so no later buy may have filled.
        Else refused.
        """
        facts: dict[str, object] = {}

        def refuse(reason: str) -> SellJudgement:
            return SellJudgement(client_order_id, reason, None, facts)

        leg = self._journal.get(client_order_id)
        if leg is None or leg.side != "sell":
            return refuse("not_a_journaled_sell")
        facts.update(symbol=leg.symbol, journal_status=leg.status)
        if leg.status not in UNRESOLVED_STATUSES:
            return refuse("leg_not_unresolved")
        row = await self._read_order(client_order_id)
        if row is None or not row.broker_order_id:
            return refuse("no_ledger_order")
        facts.update(
            order_no=row.broker_order_id,
            order_day=row.trade_day.isoformat(),
            ledger_status=row.status,
            qty=str(row.quantity),
            limit_price=str(row.price),
        )
        if row.side != "sell" or row.quantity != qty or row.price != price:
            return refuse("order_identity_mismatch")
        today = self._opened_session_day()
        if today is None:
            return refuse("krx_session_not_opened")
        if row.trade_day >= today:
            return refuse("order_day_not_closed")
        others = self._other_legs(leg.symbol, client_order_id)
        if any(other.status not in _SETTLED for other in others):
            return refuse("other_leg_unsettled")
        if not self._balance_proof_enabled:
            return refuse("balance_reads_unavailable")
        read = await self._holding_facts(leg.symbol, _ALL_ORDERS_SINCE, client_order_id)
        if read is None:
            return refuse("balance_unreadable_or_incomplete")
        live, view = read
        this = (row.broker_order_id.lstrip("0"), "sell", row.trade_day)
        keys = [(item.order_no.lstrip("0"), item.side, item.trade_day) for item in live]
        line = view.lines.get(leg.symbol)
        held = Decimal(0) if line is None else line.held_qty
        proven = self._proven_position(others)
        record = leg.pre_send
        previous = previous_trading_session("kr", today) == row.trade_day
        sold = None if line is None or not previous else line.prior_sell_qty
        before = row.baseline_qty if record is None else record.hold
        facts.update(
            held_now=str(held),
            proven_position_without_this_leg=str(proven),
            pre_send_hold=None
            if record is None or record.hold is None
            else str(record.hold),
            ledger_holding_before_send=None
            if row.baseline_qty is None
            else str(row.baseline_qty),
            previous_session_sold=None if sold is None else str(sold),
            other_orders_of_symbol=sorted(
                f"{side}:{number}:{day.isoformat()}"
                for number, side, day in keys
                if (number, side, day) != this
            ),
        )
        sells_since = [
            key for key in keys if key[1] == "sell" and key[2] >= row.trade_day
        ]
        if sells_since != [this]:
            return refuse("other_sell_orders")
        if record is not None and (record.hold is None or record.day != row.trade_day):
            return refuse("pre_send_record_unusable")
        if record is not None and row.baseline_qty not in (None, record.hold):
            return refuse("holdings_before_send_disagree")
        if line is None:
            # A zero holding: every share held before the send left with it.
            known = proven if record is None else record.hold
            if known != row.quantity or before not in (None, row.quantity):
                return refuse("zero_holding_does_not_match_the_order")
            filled = row.quantity
            status, basis = "FILLED", BALANCE_PROOF_BASIS
        else:
            if held != proven or proven < row.quantity:
                return refuse("holding_does_not_decide")
            # The proven position alone cannot show "unchanged": shares it
            # never saw can stand in for the ones this sell delivered.
            if before is None:
                return refuse("no_holding_before_the_send")
            if before != held:
                return refuse("holding_differs_from_pre_send")
            if any(key != this and key not in self._accounted(others) for key in keys):
                # Shares of an order outside this executor could stand in for
                # the ones this sell delivered.
                return refuse("orders_outside_this_executor")
            if previous:
                if sold != 0:
                    return refuse("sold_column_does_not_show_zero")
            elif any(self._may_refill(other, leg, row.trade_day) for other in others):
                return refuse("a_later_buy_could_hide_the_fill")
            filled = Decimal(0)
            status, basis = "EXPIRED", PRIOR_DAY_INFERENCE_BASIS
        floor = max(leg.filled, (await self._read_filled(row))[0])
        if filled < floor:
            return refuse("below_already_proven_fill")
        return SellJudgement(
            client_order_id,
            None,
            FillEvidence(
                row.broker_order_id,
                status,
                filled,
                row.price if filled else None,
                True,
                held_qty=filled,
                basis=basis,
            ),
            facts,
        )

    @staticmethod
    def _may_refill(buy: JournalLeg, sell: JournalLeg, order_day: date) -> bool:
        """Whether ``buy`` could have replaced shares ``sell`` delivered (hk 9179).

        The sell's own entry is excluded: it is terminal before any sell of its
        episode is sent.
        """
        return (
            buy.side == "buy"
            and buy.received > 0
            and (buy.sent_day is None or buy.sent_day >= order_day)
            and not (buy.kind == "entry" and buy.episode == sell.episode)
        )

    def _stale_due(self, sent_day: date | None) -> bool:
        """Two or more XKRX sessions old, judged inside an opened session."""
        today = self._opened_session_day()
        if sent_day is None or today is None:
            return False
        previous = previous_trading_session("kr", today)
        return previous is not None and sent_day < previous

    async def _stale_unbound(
        self, symbol: str, side: str, qty: Decimal, price: Decimal, client_order_id: str
    ) -> FillEvidence | None:
        """Stale close of a leg whose send never yielded an order number."""
        leg = self._journal.get(client_order_id)
        if (
            leg is None
            or side != "buy"
            or leg.status not in ("sending", "uncertain")
            or leg.order_no
            or not self._balance_proof_enabled
            or not self._stale_due(leg.sent_day)
        ):
            return None
        assert leg.sent_day is not None
        self._gates()
        probe = MockOrderRow("", "", "", side, qty, price, leg.sent_day)
        try:
            rows = await self._read_history(symbol, probe, client_order_id)
        except Exception as exc:
            if _control_status(exc):
                raise
            self._swallow_read(client_order_id, exc)
            return None  # no proof: the leg stays not found, others go on
        # Any row of this symbol and side that no settled leg owns could be it.
        owned = {
            (number, leg_side)
            for number, leg_side, day in self._accounted(
                self._other_legs(symbol, client_order_id)
            )
            if day == leg.sent_day
        }
        code = "02" if side == "buy" else "01"
        if any(
            row.get("pdno") == symbol
            and row.get("sll_buy_dvsn_cd") == code
            and (str(row.get("odno", "")).lstrip("0"), side) not in owned
            for row in rows
        ):
            self._read_reason(client_order_id, "matched")
            return None
        return await self._stale_close(symbol, side, leg.sent_day, "", client_order_id)

    async def _stale_close(
        self,
        symbol: str,
        side: str,
        sent_day: date,
        broker_order_id: str,
        client_order_id: str,
    ) -> FillEvidence | None:
        """Close an old **buy** as not filled when the account holds none of it.

        The caller has read the complete daily history and found no row. A filled
        buy would still be held unless a later sell removed it, so an absent
        balance line with no sell since the send proves a zero fill. A sell is
        never closed this way: shares of other strategies in the shared mock
        account could stand in for the ones it sold, and no pre-order balance is
        recorded to tell them apart. The leg is never resent.
        """
        leg = self._journal.get(client_order_id)
        if (
            side != "buy"
            or leg is None
            or leg.filled
            or not self._balance_proof_enabled
            or not self._stale_due(sent_day)
        ):
            return None
        others = self._other_legs(symbol, client_order_id)
        if any(o.side == "sell" and o.status not in _SETTLED for o in others):
            return None
        facts = await self._holding_facts(symbol, sent_day, client_order_id)
        if facts is None:
            return None
        live, view = facts
        unfilled = self._accounted([o for o in others if not o.filled])
        if any(
            item.side == "sell"
            and (item.order_no.lstrip("0"), "sell", item.trade_day) not in unfilled
            for item in live
        ):
            return None
        if symbol in view.lines or self._proven_position(others) != 0:
            return None
        logger.warning(
            "kis_mock leg closed unfilled (%s): symbol=%s side=%s sent_day=%s id=%s",
            STALE_BASIS,
            symbol,
            side,
            sent_day.isoformat(),
            client_order_id,
        )
        return FillEvidence(
            broker_order_id or None,  # type: ignore[arg-type]
            STALE_STATUS,
            Decimal(0),
            None,
            True,
            held_qty=Decimal(0),
            basis=STALE_BASIS,
        )

    async def cancel(
        self, *, symbol: str, client_order_id: str, confirm: bool
    ) -> bool | None:
        """Send one cancel. ``True``/``False``: the service accepted/refused it;
        ``None``: no cancel was due (prior-day, confirmed, rejected or filled)."""
        self._gates()
        if confirm is not True:
            raise PreDispatchRefusal("confirm=True required")
        row = await self._read_order(client_order_id)
        if row is None:
            raise KisMockOrderNotFound(client_order_id)
        if (
            row.trade_day < self._clock().astimezone(KST).date()
            or row.broker_cancel_confirmed
            or row.status == "rejected"
        ):
            return None  # Reconciliation still requires final order evidence.
        filled, _, _ = await self._read_filled(row)
        if filled == row.quantity:
            return None
        result = await self._cancel(order_no=row.broker_order_id, symbol=symbol)
        return result.get("success") is True if isinstance(result, dict) else True

    async def confirm_absence(
        self, order: Any, *, window_start: datetime, other_order_ids: frozenset[str]
    ) -> bool:
        """Never proven from the journal: a missing ledger row is not "no order"."""
        return False

    async def aclose(self) -> None:
        if self._aclose is not None:
            await self._aclose()


# ---------------------------------------------------------------------------
# Production seams (imported here so module import stays light)
# ---------------------------------------------------------------------------


def require_kis_mock_enabled() -> None:
    """The existing KIS mock config gate, fail-closed before any DB or network."""
    from app.core.config import validate_kis_mock_config

    if validate_kis_mock_config():
        raise PreDispatchRefusal("kis_mock_gates_off")


async def place_via_mock_service(
    *,
    symbol: str,
    side: str,
    qty: Decimal,
    price: Decimal,
    client_order_id: str,
    strategy: str,
    reason: str,
    pre_send_hook: Callable[[], Awaitable[None]],
) -> dict[str, Any]:
    """The one send path: the existing kis_mock place service (hard-rule 7)."""
    from app.mcp_server.tooling.order_execution import (
        OrderSendOutcomeUnknown,
        _place_order_impl,
    )
    from app.services.brokers.kis.send_outcome import (
        OrderSendDisposition,
        OrderSendOutcomeTracker,
    )

    # The tracker starts ``not_created`` and is only moved at the HTTP boundary:
    # a validation refusal or a non-5xx provider rejection therefore proves that
    # no order was created, while a POST (or 5xx) stays ambiguous.
    outcome = OrderSendOutcomeTracker()

    async def before_post() -> None:
        # A token-refresh retry can re-enter the hook after an ambiguous POST.
        # Keep its claim and preserve uncertainty before any freshness refusal.
        if outcome.disposition is not OrderSendDisposition.NOT_CREATED:
            raise OrderSendOutcomeUnknown(RuntimeError("prior KIS POST not cleared"))
        await pre_send_hook()

    result = await _place_order_impl(
        symbol=symbol,
        side=side,  # type: ignore[arg-type]
        market="kr",
        order_type="limit",
        quantity=float(qty),
        price=float(price),
        dry_run=False,
        is_mock=True,
        reason=reason,
        strategy=strategy,
        correlation_id=client_order_id,
        rung=client_order_id,
        client_order_id=client_order_id,
        pre_send_hook=before_post,
        send_outcome=outcome,
    )
    if isinstance(result, dict):
        result["_send_disposition"] = outcome.disposition.value
    return result


async def cancel_via_mock_service(*, order_no: str, symbol: str) -> dict[str, Any]:
    from app.mcp_server.tooling.orders_modify_cancel import cancel_order_impl

    return await cancel_order_impl(
        order_id=order_no, symbol=symbol, market="kr", is_mock=True
    )


async def read_mock_order(client_order_id: str) -> MockOrderRow | None:
    """The mock order ledger row of this leg (newest row for the correlation id)."""
    from sqlalchemy import select

    from app.core.db import AsyncSessionLocal
    from app.models.review import KISMockOrderLedger

    async with AsyncSessionLocal() as db:
        row = (
            (
                await db.execute(
                    select(KISMockOrderLedger)
                    .where(
                        KISMockOrderLedger.account_mode == "kis_mock",
                        KISMockOrderLedger.correlation_id == client_order_id,
                    )
                    .order_by(KISMockOrderLedger.id.desc())
                    .limit(1)
                )
            )
            .scalars()
            .first()
        )
    if row is None:
        return None
    if not row.order_no and row.status != "rejected":
        # No order number and no proven rejection: identity is unproven.
        return None
    detail = row.last_reconcile_detail
    confirmed = (
        isinstance(detail, Mapping) and detail.get("broker_cancel_confirmed") is True
    )
    return MockOrderRow(
        broker_order_id=str(row.order_no or ""),
        status=str(row.status),
        lifecycle_state=str(row.lifecycle_state),
        side=str(row.side),
        quantity=Decimal(str(row.quantity)),
        price=Decimal(str(row.price)),
        trade_day=row.trade_date.astimezone(KST).date(),
        broker_cancel_confirmed=confirmed,
        baseline_qty=None
        if row.holdings_baseline_qty is None
        else Decimal(str(row.holdings_baseline_qty)),
    )


async def read_mock_filled(
    order: MockOrderRow,
) -> tuple[Decimal, Decimal | None, datetime | None]:
    """Return the duplicate-safe fill floor, price and earliest broker fill time."""
    from sqlalchemy import func, select

    from app.core.db import AsyncSessionLocal
    from app.models.execution_ledger import (
        ExecutionLedger,
        execution_ledger_in_effect,
    )

    if not order.broker_order_id:
        return Decimal(0), None, None
    day_start = datetime.combine(order.trade_day, time.min, tzinfo=KST)
    order_key = order.broker_order_id.strip().lstrip("0") or "0"
    async with AsyncSessionLocal() as db:
        fills = await db.execute(
            select(
                ExecutionLedger.filled_qty,
                ExecutionLedger.filled_price,
                ExecutionLedger.source,
                ExecutionLedger.filled_at,
                ExecutionLedger.filled_at_basis,
            )
            .where(
                ExecutionLedger.broker == "kis",
                ExecutionLedger.account_mode == "mock",
                ExecutionLedger.instrument_type == "equity_kr",
                ExecutionLedger.currency == "KRW",
                ExecutionLedger.filled_at >= day_start,
                ExecutionLedger.filled_at < day_start + timedelta(days=1),
                func.ltrim(ExecutionLedger.broker_order_id, "0") == order_key,
                execution_ledger_in_effect(),
            )
            .order_by(ExecutionLedger.fill_seq)
        )
        rows = list(fills)
        filled, price = fill_lower_bound(
            (qty, px, source) for qty, px, source, _, _ in rows
        )
        # Fill sequences can differ for duplicate websocket executions. An
        # identical quantity/price/broker-time observation counts once. Distinct
        # or untimed observations cannot prove which execution came first.
        executions = {
            (qty, px, stamp if basis == "broker_fill_time" else None)
            for qty, px, _, stamp, basis in rows
            if qty > 0
        }
        first_fill_at = None
        if len(executions) == 1:
            ((qty, _, stamp),) = executions
            if qty == filled and stamp is not None and stamp.utcoffset() is not None:
                first_fill_at = stamp
        return filled, price, first_fill_at


async def read_symbol_orders(symbol: str, since: date) -> list[SymbolOrder]:
    """Every mock order of ``symbol`` since ``since`` (KST), in flight ones too."""
    from sqlalchemy import select

    from app.core.db import AsyncSessionLocal
    from app.models.review import KISMockOrderLedger, KISMockSignalLedger

    start = datetime.combine(since, time.min, tzinfo=KST)
    async with AsyncSessionLocal() as db:
        found = (
            await db.execute(
                select(
                    KISMockOrderLedger.order_no,
                    KISMockOrderLedger.side,
                    KISMockOrderLedger.status,
                    KISMockOrderLedger.trade_date,
                    KISMockOrderLedger.correlation_id,
                ).where(
                    KISMockOrderLedger.account_mode == "kis_mock",
                    KISMockOrderLedger.symbol == symbol,
                    KISMockOrderLedger.trade_date >= start,
                )
            )
        ).all()
        signals = (
            await db.execute(
                select(
                    KISMockSignalLedger.side,
                    KISMockSignalLedger.kst_date,
                    KISMockSignalLedger.correlation_id,
                ).where(
                    KISMockSignalLedger.account_mode == "kis_mock",
                    KISMockSignalLedger.symbol == symbol,
                    KISMockSignalLedger.decision == "order",
                    KISMockSignalLedger.kst_date >= since.isoformat(),
                )
            )
        ).all()
    return merge_order_view(
        [
            SymbolOrder(
                str(order_no or ""),
                str(side),
                str(status),
                trade.astimezone(KST).date(),
                str(correlation or ""),
            )
            for order_no, side, status, trade, correlation in found
        ],
        [
            SymbolOrder(
                "", str(side), SIGNAL_ONLY, date.fromisoformat(day), str(correlation)
            )
            for side, day, correlation in signals
        ],
    )


class _KisMockReads:
    """Lazy mock-host KIS client for the book and the security classification."""

    def __init__(self) -> None:
        self._client: Any = None

    def _connected(self):
        if self._client is None:
            from app.services.brokers.kis.client import KISClient

            self._client = KISClient(is_mock=True)
        return self._client

    async def book(self, symbol: str) -> tuple[dict[str, Any], dict[str, Any] | None]:
        return await self._connected().inquire_orderbook_snapshot(
            symbol, KRX_MARKET_CODE
        )

    async def daily_order(
        self, symbol: str, order: MockOrderRow
    ) -> list[dict[str, Any]]:
        day = order.trade_day.strftime("%Y%m%d")
        meta: dict[str, Any] = {}
        try:
            rows = await self._connected().inquire_daily_order_domestic(
                start_date=day,
                end_date=day,
                stock_code=symbol,
                side="02" if order.side == "buy" else "01",
                order_number=order.broker_order_id,
                is_mock=True,
                require_complete=True,
                response_meta=meta,
            )
        except Exception as exc:
            exc.msg_cd = meta.get("msg_cd")  # type: ignore[attr-defined]
            raise
        return DailyHistory(rows, meta.get("msg_cd"))

    async def balance(self) -> BalanceView:
        result = await self._connected()._account.fetch_my_stocks_with_completion(
            is_mock=True
        )
        lines: dict[str, BalanceLine] = {}
        for row in result["rows"]:
            held = _decimal(row.get("hldg_qty"))
            if held is None:
                return BalanceView(False, {})
            lines[str(row.get("pdno"))] = BalanceLine(
                held,
                _decimal(row.get("pchs_avg_pric")),
                _decimal(row.get("thdt_buyqty")),
                _decimal(row.get("bfdy_buy_qty")),
                _decimal(row.get("thdt_sll_qty")),
                _decimal(row.get("bfdy_sll_qty")),
            )
        return BalanceView(result["complete"] is True, lines)

    async def security_type(self, symbol: str) -> str | None:
        from app.services.kr_symbol_universe_service import get_kr_security_type

        return await get_kr_security_type(symbol)

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.close()
            self._client = None


def mock_account_ref() -> str:
    """Journal account reference of the configured KIS mock account."""
    from app.core.config import settings
    from app.services.mandate.account_ref import derive_account_ref

    identifier = getattr(settings, "kis_mock_account_no", None)
    reference = derive_account_ref(
        "kis_mock", str(identifier or ""), secret=settings.SECRET_KEY
    )
    if reference is None:
        raise ValueError("kis mock account cannot be identified")
    return reference


async def build_kis_mock_adapter(
    *, confirm: bool, read_only: bool
) -> KisMockLimitAdapter:
    """Gated adapter: the KIS mock config gate refuses before any network access.

    The gate is required for a dry run too, like the other two venues.
    """
    del read_only  # the same read-only client serves both modes
    require_kis_mock_enabled()
    reads = _KisMockReads()

    def gates() -> None:
        require_kis_mock_enabled()
        if not confirm:
            raise PreDispatchRefusal("confirm=True required")

    return KisMockLimitAdapter(
        account_ref=mock_account_ref(),
        read_book=reads.book,
        read_security_type=reads.security_type,
        place=place_via_mock_service,
        cancel=cancel_via_mock_service,
        read_order=read_mock_order,
        read_filled=read_mock_filled,
        read_daily_order=reads.daily_order,
        read_balance=reads.balance,
        read_symbol_orders=read_symbol_orders,
        gates=gates,
        aclose=reads.aclose,
    )


__all__ = [
    "BALANCE_PROOF_BASIS",
    "BalanceLine",
    "BalanceView",
    "DailyHistory",
    "JournalLeg",
    "KisBook",
    "KisMockEvidencePending",
    "KisMockFinalFillUnproven",
    "KisMockLimitAdapter",
    "KisMockOrderNotFound",
    "KisMockQuoteRefused",
    "KrxVenueRules",
    "MockOrderRow",
    "PRIOR_DAY_INFERENCE_BASIS",
    "PRE_SEND_AT_KEY",
    "PRE_SEND_COMPLETE_KEY",
    "PRE_SEND_HOLD_KEY",
    "PreSendBalance",
    "SellJudgement",
    "SIGNAL_ONLY",
    "STALE_BASIS",
    "STALE_STATUS",
    "SymbolOrder",
    "UNRESOLVED_STATUSES",
    "build_kis_mock_adapter",
    "build_reason",
    "book_time",
    "fill_lower_bound",
    "kr_tick",
    "merge_order_view",
    "krx_session",
    "parse_kis_book",
]
