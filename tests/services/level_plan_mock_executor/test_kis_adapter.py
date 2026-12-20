"""KIS mock KRX venue: book, session, gates and evidence (hk 8411)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.services.level_plan_mock_executor import constants
from app.services.level_plan_mock_executor.kis_adapter import (
    BALANCE_PROOF_BASIS,
    PRIOR_DAY_INFERENCE_BASIS,
    SIGNAL_ONLY,
    STALE_BASIS,
    STALE_STATUS,
    BalanceLine,
    BalanceView,
    DailyHistory,
    KisMockEvidencePending,
    KisMockFinalFillUnproven,
    KisMockLimitAdapter,
    KisMockOrderNotFound,
    KisMockQuoteRefused,
    MockOrderRow,
    SymbolOrder,
    book_time,
    build_kis_mock_adapter,
    kr_tick,
    krx_session,
    merge_order_view,
    parse_kis_book,
    read_symbol_orders,
)
from app.services.mock_strategy.us_broker import PreDispatchRefusal

pytestmark = pytest.mark.unit

KST = ZoneInfo("Asia/Seoul")
D = Decimal
#: 2026-12-04 is a Friday; 02:00 UTC is 11:00 KST, inside the KRX session.
NOW = datetime(2026, 12, 4, 2, 0, tzinfo=UTC)


def book_payload(
    *,
    bid="69900",
    ask="69950",
    at: datetime | None = None,
    bid_qty="120",
    ask_qty="80",
) -> dict:
    stamp = (at or NOW).astimezone(KST)
    return {
        "aspr_acpt_hour": stamp.strftime("%H%M%S"),
        "stck_bsop_date": stamp.strftime("%Y%m%d"),
        "askp1": ask,
        "askp_rsqn1": ask_qty,
        "bidp1": bid,
        "bidp_rsqn1": bid_qty,
    }


class KisVenue:
    """A fake KRX book and mock ledger behind the adapter's seams."""

    def __init__(self, *, bid="69900", ask="69950", clock=lambda: NOW):
        self.bid, self.ask = D(bid), D(ask)
        self.now = clock()
        #: Extra output2 block (the broker date can live there).
        self.output2: dict | None = None
        self.book_at: datetime | None = None  # None -> one second before the clock
        self.book_error: Exception | None = None
        self.security_type = "STOCK"
        self.orders: dict[str, dict] = {}
        self.sent: list[dict] = []
        self.cancels: list[str] = []
        self.place_result: dict | None = None
        #: (side or None, response) refused in order before the broker.
        self.refuse_next_place: list[tuple[str | None, dict]] = []
        self.place_error: Exception | None = None
        self.auto_fill = True
        #: Simulates slow validation before the POST: move the clock first.
        self.advance_on_place: timedelta | None = None
        self.counter = 0

    def clock(self) -> datetime:
        return self.now

    async def read_book(self, symbol: str) -> tuple[dict, dict | None]:
        if self.book_error is not None:
            raise self.book_error
        at = self.book_at or (self.clock() - timedelta(seconds=1))
        return book_payload(bid=str(self.bid), ask=str(self.ask), at=at), self.output2

    async def read_security_type(self, symbol: str) -> str | None:
        return self.security_type

    async def place(self, **kwargs) -> dict:
        self.sent.append(dict(kwargs))
        if self.advance_on_place is not None:
            self.now += self.advance_on_place
        hook = kwargs.get("pre_send_hook")
        if hook is not None:
            await hook()  # the service fires it immediately before its POST
        if self.place_error is not None:
            raise self.place_error
        if self.refuse_next_place and (
            self.refuse_next_place[0][0] in (None, kwargs["side"])
        ):
            return self.refuse_next_place.pop(0)[1]
        if self.place_result is not None:
            return self.place_result
        cid = kwargs["client_order_id"]
        self.counter += 1
        order = {
            "broker_order_id": f"{self.counter:010d}",
            "side": kwargs["side"],
            "qty": kwargs["qty"],
            "price": kwargs["price"],
            "status": "accepted",
            "lifecycle": "accepted",
            "filled": D("0"),
            "cancel_confirmed": False,
        }
        self.orders[cid] = order
        if self.auto_fill and (
            (kwargs["side"] == "buy" and self.ask <= kwargs["price"])
            or (kwargs["side"] == "sell" and self.bid >= kwargs["price"])
        ):
            self.fill(cid)
        return {"success": True, "order_no": order["broker_order_id"]}

    def fill(
        self, cid: str, qty: Decimal | None = None, *, settle: bool = True
    ) -> None:
        order = self.orders[cid]
        order["filled"] = order["qty"] if qty is None else qty
        if order["filled"] == order["qty"]:
            order["status"] = "accepted"
            order["lifecycle"] = "reconciled" if settle else "accepted"
        else:
            order["status"], order["lifecycle"] = "accepted", "fill"

    def cancel_order(self, cid: str) -> None:
        order = self.orders[cid]
        order["status"], order["lifecycle"] = "accepted", "cancelled"
        order["cancel_confirmed"] = True

    async def cancel(self, *, order_no: str, symbol: str) -> dict:
        self.cancels.append(order_no)
        for cid, order in self.orders.items():
            if order["broker_order_id"] == order_no:
                self.cancel_order(cid)
        return {"success": True}

    async def read_order(self, cid: str) -> MockOrderRow | None:
        order = self.orders.get(cid)
        if order is None:
            return None
        return MockOrderRow(
            broker_order_id=order["broker_order_id"],
            status=order["status"],
            lifecycle_state=order["lifecycle"],
            side=order["side"],
            quantity=order["qty"],
            price=order["price"],
            trade_day=order.get("trade_day", self.now.astimezone(KST).date()),
            broker_cancel_confirmed=order.get("cancel_confirmed", False),
        )

    async def read_filled(
        self, row: MockOrderRow
    ) -> tuple[Decimal, Decimal | None, datetime | None]:
        for order in self.orders.values():
            if order["broker_order_id"] == row.broker_order_id:
                filled = order["filled"]
                return filled, (row.price if filled else None), None
        return D("0"), None, None

    async def read_daily_order(self, symbol: str, row: MockOrderRow) -> list[dict]:
        for order in self.orders.values():
            if order["broker_order_id"] == row.broker_order_id and order.get(
                "cancel_confirmed"
            ):
                return [
                    {
                        "odno": row.broker_order_id,
                        "ord_dt": row.trade_day.strftime("%Y%m%d"),
                        "pdno": symbol,
                        "sll_buy_dvsn_cd": "02" if row.side == "buy" else "01",
                        "ord_qty": str(row.quantity),
                        "ord_unpr": str(row.price),
                        "tot_ccld_qty": str(order["filled"]),
                        "avg_prvs": str(row.price),
                        "rmn_qty": "0",
                    }
                ]
        return []

    def adapter(
        self, *, gates=None, confirm=True, read_daily_order=None
    ) -> KisMockLimitAdapter:
        return KisMockLimitAdapter(
            account_ref="acct-test",
            read_book=self.read_book,
            read_security_type=self.read_security_type,
            place=self.place,
            cancel=self.cancel,
            read_order=self.read_order,
            read_filled=self.read_filled,
            read_daily_order=read_daily_order or self.read_daily_order,
            gates=gates or (lambda: None),
            clock=self.clock,
        )


# ----- book and session -------------------------------------------------------


def test_book_reads_both_sides_with_the_broker_timestamp():
    book = parse_kis_book(book_payload(at=NOW - timedelta(seconds=2)), NOW)
    assert book.problem is None
    assert (book.best_bid, book.best_ask) == (D("69900"), D("69950"))
    assert book.book_at == NOW - timedelta(seconds=2)


def test_book_without_a_stamp_is_unusable():
    payload = book_payload()
    payload.pop("aspr_acpt_hour")
    payload.pop("stck_bsop_date")
    assert parse_kis_book(payload, NOW).problem == "no_book_time"


def test_a_stamp_ahead_of_the_response_is_not_a_book_time():
    payload = book_payload(at=NOW + timedelta(seconds=10))
    assert book_time(payload["aspr_acpt_hour"], payload["stck_bsop_date"], NOW) is None


def test_a_stamp_without_a_date_before_midnight_belongs_to_the_previous_day():
    # 00:00:10 KST response, book stamped 23:59:55 -> previous KST day
    received = datetime(2026, 12, 4, 0, 0, 10, tzinfo=KST)
    resolved = book_time("235955", None, received)
    assert resolved == datetime(2026, 12, 3, 23, 59, 55, tzinfo=KST)


@pytest.mark.parametrize(
    ("payload_edit", "problem"),
    [
        ({"bidp1": "70000"}, "crossed_book"),
        ({"askp1": "0", "askp_rsqn1": "0"}, "best_ask_missing"),
        ({"bidp1": "0", "bidp_rsqn1": "0"}, "best_bid_missing"),
        ({"askp2": "not-a-price", "askp_rsqn2": "5"}, "invalid_level"),
    ],
)
def test_a_broken_book_is_refused(payload_edit, problem):
    payload = {**book_payload(), **payload_edit}
    assert parse_kis_book(payload, NOW).problem == problem


def test_the_session_is_the_xkrx_regular_session_only():
    assert krx_session(datetime(2026, 12, 4, 9, 0, tzinfo=KST)) == "krx_regular"
    assert krx_session(datetime(2026, 12, 4, 15, 29, 59, tzinfo=KST)) == "krx_regular"
    assert krx_session(datetime(2026, 12, 4, 15, 30, tzinfo=KST)) is None
    assert krx_session(datetime(2026, 12, 4, 8, 59, tzinfo=KST)) is None
    assert krx_session(datetime(2026, 12, 5, 11, 0, tzinfo=KST)) is None  # Saturday
    assert krx_session(datetime(2026, 12, 4, 16, 30, tzinfo=KST)) is None  # KRX after


def test_ticks_come_from_the_krx_table():
    assert kr_tick(D("70000"), "STOCK") == D("100")
    assert kr_tick(D("4500"), "STOCK") == D("5")


# ----- adapter ----------------------------------------------------------------


@pytest.mark.asyncio
async def test_quote_outside_the_session_and_a_stale_quote_refuse():
    venue = KisVenue(clock=lambda: datetime(2026, 12, 4, 16, 0, tzinfo=KST))
    adapter = venue.adapter()
    with pytest.raises(KisMockQuoteRefused, match="krx_session_closed"):
        await adapter.quote("005930")

    venue = KisVenue()
    venue.book_at = NOW - timedelta(seconds=30)
    adapter = venue.adapter()
    quote = await adapter.quote("005930")
    assert quote.session == "krx_regular"
    assert quote.venue == "KRX"
    # A stale book still reads, but it never authorizes a send.
    assert await adapter.send_preflight("005930", "buy", D("3"), D("70000"), "cid") == (
        "no_authorizing_quote"
    )


@pytest.mark.asyncio
async def test_a_fresh_krx_quote_authorizes_a_buy():
    venue = KisVenue()
    adapter = venue.adapter()
    quote = await adapter.quote("005930")
    assert quote.observed_at == NOW - timedelta(seconds=1)
    assert (
        await adapter.send_preflight("005930", "buy", D("3"), D("70000"), "cid") is None
    )


@pytest.mark.asyncio
async def test_an_authorization_that_only_aged_is_renewed_by_the_send_check():
    # hk 8683: the decision accepted this book; reads since only aged it.
    venue = KisVenue()
    adapter = venue.adapter()
    await adapter.quote("005930")
    venue.now += timedelta(seconds=6)
    assert (
        await adapter.send_preflight("005930", "buy", D("3"), D("70000"), "cid") is None
    )


@pytest.mark.asyncio
async def test_a_renewal_never_authorizes_a_book_that_is_itself_stale():
    venue = KisVenue()
    venue.book_at = NOW - timedelta(seconds=3)  # fresh when decided
    adapter = venue.adapter()
    await adapter.quote("005930")
    venue.now += timedelta(seconds=6)  # the same book is now 9 s old
    assert await adapter.send_preflight("005930", "buy", D("3"), D("70000"), "cid") == (
        "no_authorizing_quote"
    )


@pytest.mark.asyncio
async def test_a_renewal_that_cannot_read_the_book_refuses_the_send():
    venue = KisVenue()
    adapter = venue.adapter()
    await adapter.quote("005930")
    venue.now += timedelta(seconds=6)
    venue.book_error = RuntimeError("book unreadable")
    with pytest.raises(RuntimeError):
        await adapter.send_preflight("005930", "buy", D("3"), D("70000"), "cid")


def test_the_adapter_and_the_decision_core_share_one_age_rule():
    from app.services.level_plan_mock_executor import core
    from app.services.level_plan_mock_executor.kis_adapter import QUOTE_MAX_AGE

    assert QUOTE_MAX_AGE == core.QUOTE_AGE_CEILING == timedelta(seconds=5)


@pytest.mark.asyncio
async def test_a_blocked_place_keeps_the_service_reason_codes():
    venue = KisVenue()
    venue.place_result = {
        "success": False,
        "pre_send_blocked": True,
        "reason_codes": ["ask_above_limit", "quote_unavailable"],
        "_send_disposition": "not_created",
    }
    adapter = venue.adapter()
    await adapter.quote("005930")

    with pytest.raises(PreDispatchRefusal, match="place_not_created") as caught:
        await adapter.place_limit(
            symbol="005930",
            side="buy",
            qty=D("3"),
            price=D("70000"),
            client_order_id="lpm-e0-0123456789abcdef012345",
            confirm=True,
            strategy="level_plan.level-plan-v2-rule-1",
        )
    assert caught.value.detail == "ask_above_limit,quote_unavailable"


@pytest.mark.asyncio
async def test_place_requires_confirm_gates_and_an_attribution_strategy():
    venue = KisVenue()
    adapter = venue.adapter()
    await adapter.quote("005930")
    with pytest.raises(PreDispatchRefusal, match="confirm"):
        await adapter.place_limit(
            symbol="005930",
            side="buy",
            qty=D("3"),
            price=D("70000"),
            client_order_id="lpm-e0-0123456789abcdef012345",
            confirm=False,
            strategy="level_plan.level-plan-v2-rule-1",
        )
    with pytest.raises(PreDispatchRefusal, match="attribution"):
        await adapter.place_limit(
            symbol="005930",
            side="buy",
            qty=D("3"),
            price=D("70000"),
            client_order_id="lpm-e0-0123456789abcdef012345",
            confirm=True,
            strategy=None,
        )
    assert venue.sent == []

    def gates():
        raise PreDispatchRefusal("kis_mock_gates_off")

    gated = venue.adapter(gates=gates)
    with pytest.raises(PreDispatchRefusal, match="kis_mock_gates_off"):
        await gated.place_limit(
            symbol="005930",
            side="buy",
            qty=D("3"),
            price=D("70000"),
            client_order_id="lpm-e0-0123456789abcdef012345",
            confirm=True,
            strategy="level_plan.level-plan-v2-rule-1",
        )
    assert venue.sent == []


@pytest.mark.asyncio
async def test_a_proven_pre_send_refusal_never_becomes_an_order():
    venue = KisVenue()
    venue.place_result = {"success": False, "error_code": "attribution_required"}
    adapter = venue.adapter()
    await adapter.quote("005930")
    with pytest.raises(PreDispatchRefusal, match="attribution_required"):
        await adapter.place_limit(
            symbol="005930",
            side="buy",
            qty=D("3"),
            price=D("70000"),
            client_order_id="lpm-e0-0123456789abcdef012345",
            confirm=True,
            strategy="level_plan.level-plan-v2-rule-1",
        )


@pytest.mark.asyncio
async def test_a_failed_place_whose_outcome_is_unknown_stays_pending():
    venue = KisVenue()
    venue.place_result = {"success": False, "error": "broker error"}
    adapter = venue.adapter()
    await adapter.quote("005930")
    with pytest.raises(KisMockEvidencePending):
        await adapter.place_limit(
            symbol="005930",
            side="buy",
            qty=D("3"),
            price=D("70000"),
            client_order_id="lpm-e0-0123456789abcdef012345",
            confirm=True,
            strategy="level_plan.level-plan-v2-rule-1",
        )


@pytest.mark.asyncio
async def test_evidence_comes_from_the_ledger_not_the_place_response():
    venue = KisVenue()
    adapter = venue.adapter()
    venue.orders["cid"] = {
        "broker_order_id": "O0001",
        "side": "buy",
        "qty": D("3"),
        "price": D("70000"),
        "status": "accepted",
        "lifecycle": "accepted",
        "filled": D("2"),
    }
    evidence = await adapter.evidence(
        symbol="005930", side="buy", qty=D("3"), price=D("70000"), client_order_id="cid"
    )
    assert (evidence.filled_qty, evidence.status, evidence.terminal) == (
        D("2"),
        "PARTIALLY_FILLED",
        False,
    )

    venue.orders["cid"]["filled"] = D("3")
    venue.orders["cid"]["lifecycle"] = "reconciled"
    evidence = await adapter.evidence(
        symbol="005930", side="buy", qty=D("3"), price=D("70000"), client_order_id="cid"
    )
    assert (evidence.status, evidence.terminal) == ("FILLED", True)

    venue.orders["cid"].update(status="rejected", lifecycle="failed", filled=D("0"))
    evidence = await adapter.evidence(
        symbol="005930", side="buy", qty=D("3"), price=D("70000"), client_order_id="cid"
    )
    assert (evidence.status, evidence.filled_qty, evidence.terminal) == (
        "REJECTED",
        D("0"),
        True,
    )


@pytest.mark.asyncio
async def test_a_missing_ledger_row_proves_nothing():
    adapter = KisVenue().adapter()
    with pytest.raises(KisMockOrderNotFound):
        await adapter.evidence(
            symbol="005930",
            side="buy",
            qty=D("3"),
            price=D("70000"),
            client_order_id="cid",
        )


@pytest.mark.asyncio
async def test_evidence_identity_mismatch_is_an_error():
    venue = KisVenue()
    venue.orders["cid"] = {
        "broker_order_id": "O0001",
        "side": "sell",
        "qty": D("3"),
        "price": D("70000"),
        "status": "accepted",
        "lifecycle": "accepted",
        "filled": D("0"),
    }
    with pytest.raises(ValueError, match="identity"):
        await venue.adapter().evidence(
            symbol="005930",
            side="buy",
            qty=D("3"),
            price=D("70000"),
            client_order_id="cid",
        )


@pytest.mark.asyncio
async def test_cancel_addresses_the_ledgers_own_order_number():
    venue = KisVenue()
    venue.orders["cid"] = {
        "broker_order_id": "O0007",
        "side": "buy",
        "qty": D("3"),
        "price": D("70000"),
        "status": "accepted",
        "lifecycle": "accepted",
        "filled": D("0"),
    }
    await venue.adapter().cancel(symbol="005930", client_order_id="cid", confirm=True)
    assert venue.cancels == ["O0007"]


@pytest.mark.asyncio
async def test_journal_absence_is_never_proven():
    adapter = KisVenue().adapter()
    proven = await adapter.confirm_absence(
        None, window_start=NOW, other_order_ids=frozenset()
    )
    assert proven is False


@pytest.mark.asyncio
async def test_the_book_reader_asks_for_the_krx_market_only():
    from app.services.level_plan_mock_executor.kis_adapter import (
        KRX_MARKET_CODE,
        _KisMockReads,
    )

    class Client:
        def __init__(self):
            self.calls = []

        async def inquire_orderbook_snapshot(self, symbol, market):
            self.calls.append((symbol, market))
            return book_payload(), None

    reads = _KisMockReads()
    reads._client = Client()
    assert await reads.book("005930") == (book_payload(), None)

    assert KRX_MARKET_CODE == "J"
    assert reads._client.calls == [("005930", "J")]


def test_the_krw_cap_is_the_kis_mock_shells_locked_single_order_cap():
    from app.services.kis_mock_runner.envelope import HardEnvelope

    assert (
        constants.LOCKED_LIMITS["max_order_notional_krw"]
        == HardEnvelope().max_single_notional_krw
    )


@pytest.mark.asyncio
async def test_complete_fill_coverage_is_terminal_even_while_the_ledger_is_accepted():
    """The mock reconciler can leave a full fill at ``fill`` and stop scanning it."""
    venue = KisVenue()
    venue.orders["cid"] = {
        "broker_order_id": "O0001",
        "side": "buy",
        "qty": D("3"),
        "price": D("70000"),
        "status": "accepted",
        "lifecycle": "fill",
        "filled": D("3"),
        "cancel_confirmed": False,
    }
    evidence = await venue.adapter().evidence(
        symbol="005930", side="buy", qty=D("3"), price=D("70000"), client_order_id="cid"
    )
    assert (evidence.status, evidence.filled_qty, evidence.terminal) == (
        "FILLED",
        D("3"),
        True,
    )


@pytest.mark.asyncio
async def test_a_soft_cancel_or_an_inferred_expiry_is_not_terminal():
    venue = KisVenue()
    for lifecycle in ("cancelled", "expired"):
        venue.orders["cid"] = {
            "broker_order_id": "O0001",
            "side": "buy",
            "qty": D("3"),
            "price": D("70000"),
            "status": "accepted",
            "lifecycle": lifecycle,
            "filled": D("0"),
            "cancel_confirmed": False,
        }
        evidence = await venue.adapter().evidence(
            symbol="005930",
            side="buy",
            qty=D("3"),
            price=D("70000"),
            client_order_id="cid",
        )
        assert (evidence.status, evidence.terminal) == ("ACCEPTED", False)


@pytest.mark.asyncio
async def test_a_broker_confirmed_cancel_requires_final_fill_evidence():
    venue = KisVenue()
    venue.orders["cid"] = {
        "broker_order_id": "0000000001",
        "side": "buy",
        "qty": D("3"),
        "price": D("70000"),
        "status": "accepted",
        "lifecycle": "cancelled",
        "filled": D("1"),
        "cancel_confirmed": True,
    }

    async def empty_history(*_):
        return []

    request = {
        "symbol": "005930",
        "side": "buy",
        "qty": D("3"),
        "price": D("70000"),
        "client_order_id": "cid",
    }
    with pytest.raises(KisMockFinalFillUnproven, match="missing final"):
        await venue.adapter(read_daily_order=empty_history).evidence(**request)
    evidence = await venue.adapter().evidence(**request)
    assert (evidence.status, evidence.filled_qty, evidence.terminal) == (
        "CANCELED",
        D("1"),
        True,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("overrides", "repeat_overrides", "terminal_fill"),
    [
        ({}, None, D("1")),
        ({}, {}, D("1")),
        ({}, {"tot_ccld_qty": "2"}, None),
        ({"odno": "12346"}, None, None),
        ({"ord_dt": "20261204"}, None, None),
        ({"pdno": "000660"}, None, None),
        ({"sll_buy_dvsn_cd": "02"}, None, None),
        ({"ord_qty": "4"}, None, None),
        ({"ord_unpr": "70100"}, None, None),
        ({"tot_ccld_qty": "2", "rjct_qty": "1"}, None, D("2")),
        ({"rmn_qty": "2"}, None, D("1")),  # hk 8684: exact prior-day match -> expired
        ({"rmn_qty": "2", "rjct_qty": "2"}, None, D("1")),
        ({"rmn_qty": "2", "cncl_yn": "Y", "cncl_cfrm_qty": "2"}, None, D("1")),
        ({"rmn_qty": "2", "cncl_yn": "Y", "cncl_cfrm_qty": "1"}, None, None),
        ({"rmn_qty": "2", "cncl_cfrm_qty": "1"}, None, None),
        ({"tot_ccld_qty": "1.5"}, None, None),
        ({"avg_prvs": "NaN"}, None, None),
    ],
)
async def test_prior_day_target_closes_only_with_order_bound_final_fill_coverage(
    overrides, repeat_overrides, terminal_fill
):
    venue = KisVenue()
    order_day = NOW.astimezone(KST).date() - timedelta(days=1)
    client_id = "lpm-t0-0123456789abcdef012345"
    venue.orders[client_id] = {
        "broker_order_id": "0000012345",
        "side": "sell",
        "qty": D("3"),
        "price": D("70000"),
        "status": "accepted",
        "lifecycle": "stale",
        "filled": D("1"),
        "trade_day": order_day,
    }
    snapshot = {
        "odno": "12345",
        "ord_dt": "20261203",
        "pdno": "005930",
        "sll_buy_dvsn_cd": "01",
        "ord_qty": "3",
        "ord_unpr": "70000",
        "tot_ccld_qty": "1",
        "avg_prvs": "70050",
        "rmn_qty": "0",
        "rjct_qty": "0",
        "cncl_yn": "N",
    } | overrides

    async def read_daily_order(symbol, order):
        assert (symbol, order.broker_order_id, order.trade_day) == (
            "005930",
            "0000012345",
            order_day,
        )
        if repeat_overrides is None:
            return [snapshot]
        return [snapshot, snapshot | repeat_overrides]

    adapter = venue.adapter(read_daily_order=read_daily_order)
    request = {
        "symbol": "005930",
        "side": "sell",
        "qty": D("3"),
        "price": D("70000"),
        "client_order_id": client_id,
    }
    if terminal_fill is None:
        with pytest.raises(KisMockFinalFillUnproven, match="missing final"):
            await adapter.evidence(**request)
        return
    evidence = await adapter.evidence(**request)
    assert (
        evidence.status,
        evidence.terminal,
        evidence.filled_qty,
        evidence.price,
    ) == (
        "EXPIRED" if overrides == {"rmn_qty": "2"} else "CANCELED",
        True,
        terminal_fill,
        D("70050"),
    )


@pytest.mark.asyncio
async def test_a_rejected_row_without_an_order_number_is_terminal_zero_fill():
    venue = KisVenue()
    venue.orders["cid"] = {
        "broker_order_id": "",
        "side": "buy",
        "qty": D("3"),
        "price": D("70000"),
        "status": "rejected",
        "lifecycle": "failed",
        "filled": D("0"),
        "cancel_confirmed": False,
    }
    evidence = await venue.adapter().evidence(
        symbol="005930", side="buy", qty=D("3"), price=D("70000"), client_order_id="cid"
    )
    assert (evidence.status, evidence.filled_qty, evidence.terminal) == (
        "REJECTED",
        D("0"),
        True,
    )


def test_duplicate_fill_rows_are_never_summed():
    from app.services.execution_intent_gateway.query import fill_floor_by_order_day
    from app.services.level_plan_mock_executor.kis_adapter import fill_lower_bound

    filled_at = datetime(2026, 12, 4, 2, 0, tzinfo=UTC)
    rows = [
        (D("1"), D("70000"), "websocket"),
        (D("1"), D("70100"), "websocket"),
    ]
    assert fill_lower_bound(rows) == (D("1"), D("70000"))
    with_authority = [*rows, (D("2"), D("70050"), "reconciler")]
    assert fill_lower_bound(with_authority) == (D("2"), D("70050"))
    assert fill_lower_bound([]) == (D(0), None)

    # the same rule as the E1 duplicate-safe lower bound (hk 8004): one order,
    # three rows for the same execution pairs
    day = filled_at.astimezone(KST).strftime("%Y%m%d")
    e1_rows = [
        ("12345", quantity, source, filled_at)
        for quantity, _price, source in with_authority
    ]
    order_days = {("12345", day)}
    assert fill_floor_by_order_day(e1_rows, order_days) == {("12345", day): 2}
    assert fill_lower_bound(rows)[0] == D("1")


@pytest.mark.asyncio
@pytest.mark.parametrize("problem", [None, "stale", "ask_above_limit"])
async def test_the_post_hook_refreshes_after_the_initial_book_ages(
    problem, monkeypatch
):
    from app.services.brokers.kis.pre_send import PreSendFreshnessError

    venue = KisVenue()
    adapter = venue.adapter()
    venue.book_at = NOW - timedelta(seconds=4)
    await adapter.quote("005930")
    refreshes = 0

    async def refresh(symbol):
        nonlocal refreshes
        refreshes += 1
        if problem != "stale":
            venue.book_at = None
        if problem == "ask_above_limit":
            venue.ask = D("70010")
        return await venue.read_book(symbol)

    real_place = venue.place

    async def place(**kwargs):
        venue.now += timedelta(seconds=2)
        await kwargs["pre_send_hook"]()
        venue.now += timedelta(seconds=1)
        # The VTS gate can rerun the hook after the read consumes a permit.
        return await real_place(**kwargs)

    monkeypatch.setattr(adapter, "_read_book", refresh)
    monkeypatch.setattr(adapter, "_place", place)
    order = {
        "symbol": "005930",
        "side": "buy",
        "qty": D("3"),
        "price": D("70000"),
        "client_order_id": "lpm-e0-0123456789abcdef012345",
        "confirm": True,
        "strategy": "level_plan.level-plan-v2-rule-1",
    }
    if problem is None:
        assert (await adapter.place_limit(**order)).filled_qty == D("3")
    else:
        with pytest.raises(PreSendFreshnessError):
            await adapter.place_limit(**order)
        assert not venue.orders
    assert refreshes == 1


@pytest.mark.asyncio
async def test_a_not_created_place_failure_is_a_pre_send_refusal():
    venue = KisVenue()
    venue.place_result = {"success": False, "_send_disposition": "not_created"}
    adapter = venue.adapter()
    await adapter.quote("005930")

    with pytest.raises(PreDispatchRefusal, match="place_not_created"):
        await adapter.place_limit(
            symbol="005930",
            side="buy",
            qty=D("3"),
            price=D("70000"),
            client_order_id="lpm-e0-0123456789abcdef012345",
            confirm=True,
            strategy="level_plan.level-plan-v2-rule-1",
        )


@pytest.mark.asyncio
async def test_the_gate_refuses_a_missing_mock_config(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "kis_mock_enabled", False)
    with pytest.raises(PreDispatchRefusal, match="kis_mock_gates_off"):
        await build_kis_mock_adapter(confirm=False, read_only=True)


@pytest.mark.asyncio
async def test_duplicate_websocket_rows_keep_the_order_working_through_evidence(
    monkeypatch,
):
    from contextlib import asynccontextmanager

    from app.core import db
    from app.services.level_plan_mock_executor.kis_adapter import read_mock_filled

    class FillSession:
        async def execute(self, statement):
            assert "sum(" not in str(statement).lower()
            return [(D("1"), D("70000"), "websocket", None, None)] * 2

    @asynccontextmanager
    async def fill_session():
        yield FillSession()

    async def read_order(_client_id):
        return MockOrderRow(
            broker_order_id="000123",
            status="accepted",
            lifecycle_state="accepted",
            side="buy",
            quantity=D("2"),
            price=D("70000"),
            trade_day=KisVenue().now.astimezone(KST).date(),
        )

    monkeypatch.setattr(db, "AsyncSessionLocal", fill_session)
    adapter = KisVenue().adapter()
    adapter._read_order = read_order
    adapter._read_filled = read_mock_filled
    result = await adapter.evidence(
        symbol="005930",
        side="buy",
        qty=D("2"),
        price=D("70000"),
        client_order_id="lpm-e0-0123456789abcdef012345",
    )
    assert result.status == "PARTIALLY_FILLED"
    assert result.filled_qty == D("1")
    assert result.terminal is False


@pytest.mark.asyncio
@pytest.mark.parametrize("reported", ["1", "2", "3"])
async def test_daily_cumulative_fill_checks_the_floor_and_proves_multi_execution(
    reported,
):
    venue = KisVenue()
    venue.orders["cid"] = {
        "broker_order_id": "0000000001",
        "side": "buy",
        "qty": D("3"),
        "price": D("70000"),
        "status": "accepted",
        "lifecycle": "fill",
        "filled": D("2"),
    }

    async def daily_order(symbol, order):
        return [
            {
                "odno": "1",
                "ord_dt": order.trade_day.strftime("%Y%m%d"),
                "pdno": symbol,
                "sll_buy_dvsn_cd": "02",
                "ord_qty": "3",
                "ord_unpr": "70000",
                "tot_ccld_qty": reported,
                "avg_prvs": "69900",
                "rmn_qty": str(3 - int(reported)),
            }
        ]

    adapter = venue.adapter(read_daily_order=daily_order)
    request = {
        "symbol": "005930",
        "side": "buy",
        "qty": D("3"),
        "price": D("70000"),
        "client_order_id": "cid",
    }
    if reported == "1":
        with pytest.raises(KisMockFinalFillUnproven, match="below ledger floor"):
            await adapter.evidence(**request)
        return
    evidence = await adapter.evidence(**request)
    assert evidence.price == D("69900")
    assert (evidence.filled_qty, evidence.terminal, evidence.status) == (
        D(reported),
        reported == "3",
        "FILLED" if reported == "3" else "PARTIALLY_FILLED",
    )


@pytest.mark.asyncio
async def test_prior_day_full_ledger_quantity_still_requires_a_daily_terminal_row():
    venue = KisVenue()
    venue.orders["cid"] = {
        "broker_order_id": "0000000001",
        "side": "buy",
        "qty": D("3"),
        "price": D("70000"),
        "status": "accepted",
        "lifecycle": "reconciled",
        "filled": D("3"),
        "trade_day": NOW.astimezone(KST).date() - timedelta(days=1),
    }

    with pytest.raises(KisMockFinalFillUnproven, match="missing final"):
        await venue.adapter().evidence(
            symbol="005930",
            side="buy",
            qty=D("3"),
            price=D("70000"),
            client_order_id="cid",
        )
    await venue.adapter().cancel(symbol="005930", client_order_id="cid", confirm=True)
    assert venue.cancels == []


def _prior_day_venue(*, ledger_filled: str = "0"):
    venue = KisVenue()
    venue.orders["cid"] = {
        "broker_order_id": "0000000001",
        "side": "buy",
        "qty": D("3"),
        "price": D("70000"),
        "status": "accepted",
        "lifecycle": "accepted",
        "filled": D(ledger_filled),
        "trade_day": NOW.astimezone(KST).date() - timedelta(days=1),
    }
    return venue


def _history_row(order, **overrides):
    return {
        "odno": "1",
        "ord_dt": order.trade_day.strftime("%Y%m%d"),
        "pdno": "005930",
        "sll_buy_dvsn_cd": "02",
        "ord_qty": "3",
        "ord_unpr": "70000",
        "tot_ccld_qty": "0",
        "avg_prvs": "0",
        "rmn_qty": "3",
        "rjct_qty": "0",
        "cncl_cfrm_qty": "0",
        "cncl_yn": "N",
    } | overrides


_REQUEST = {
    "symbol": "005930",
    "side": "buy",
    "qty": D("3"),
    "price": D("70000"),
    "client_order_id": "cid",
}


@pytest.mark.asyncio
async def test_prior_day_exact_match_with_zero_fill_is_expired_by_inference():
    venue = _prior_day_venue()

    async def history(symbol, order):
        return [_history_row(order)]

    evidence = await venue.adapter(read_daily_order=history).evidence(**_REQUEST)
    assert (evidence.status, evidence.terminal, evidence.filled_qty) == (
        "EXPIRED",
        True,
        D("0"),
    )
    assert evidence.basis == PRIOR_DAY_INFERENCE_BASIS


@pytest.mark.asyncio
async def test_prior_day_exact_match_with_partial_fill_keeps_the_fill_and_average():
    venue = _prior_day_venue(ledger_filled="1")

    async def history(symbol, order):
        return [_history_row(order, tot_ccld_qty="2", avg_prvs="69900", rmn_qty="1")]

    evidence = await venue.adapter(read_daily_order=history).evidence(**_REQUEST)
    assert (
        evidence.status,
        evidence.terminal,
        evidence.filled_qty,
        evidence.price,
    ) == (
        "EXPIRED",
        True,
        D("2"),
        D("69900"),
    )
    assert evidence.held_qty == D("2")
    assert evidence.basis == PRIOR_DAY_INFERENCE_BASIS


@pytest.mark.asyncio
async def test_a_direct_broker_terminal_row_carries_no_inference_basis():
    venue = _prior_day_venue(ledger_filled="1")

    async def history(symbol, order):
        return [_history_row(order, tot_ccld_qty="1", avg_prvs="70000", rmn_qty="0")]

    evidence = await venue.adapter(read_daily_order=history).evidence(**_REQUEST)
    assert evidence.terminal is True
    assert evidence.basis is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "history",
    [
        [],  # no row for the order
        "mismatch",  # another quantity
        "below_floor",
    ],
)
async def test_prior_day_inference_needs_a_matching_complete_read(history):
    venue = _prior_day_venue(ledger_filled="2" if history == "below_floor" else "0")

    async def read(symbol, order):
        if history == []:
            return []
        if history == "mismatch":
            return [_history_row(order, ord_qty="4")]
        return [_history_row(order, tot_ccld_qty="1", rmn_qty="2")]

    with pytest.raises(KisMockFinalFillUnproven):
        await venue.adapter(read_daily_order=read).evidence(**_REQUEST)


@pytest.mark.asyncio
async def test_an_incomplete_history_read_never_settles_a_prior_day_order():
    venue = _prior_day_venue()

    async def incomplete(symbol, order):
        raise RuntimeError("KIS daily order history incomplete")

    with pytest.raises(RuntimeError, match="incomplete"):
        await venue.adapter(read_daily_order=incomplete).evidence(**_REQUEST)


@pytest.mark.asyncio
async def test_a_same_day_order_is_never_expired_by_inference():
    venue = KisVenue()
    venue.orders["cid"] = {
        "broker_order_id": "0000000001",
        "side": "buy",
        "qty": D("3"),
        "price": D("70000"),
        "status": "accepted",
        "lifecycle": "accepted",
        "filled": D("0"),
    }

    async def history(symbol, order):
        return [_history_row(order)]

    evidence = await venue.adapter(read_daily_order=history).evidence(**_REQUEST)
    assert (evidence.terminal, evidence.status, evidence.basis) == (
        False,
        "ACCEPTED",
        None,
    )


@pytest.mark.asyncio
async def test_a_cancel_is_never_sent_for_a_prior_day_order():
    venue = _prior_day_venue()
    await venue.adapter().cancel(symbol="005930", client_order_id="cid", confirm=True)
    assert venue.cancels == []


# ----- balance proof while the VTS daily history is empty (hk 8682) ----------


def _balance_adapter(
    venue,
    *,
    lines=None,
    complete=True,
    orders=None,
    history=None,
):
    """Adapter whose daily history is empty and whose balance is the evidence."""

    async def empty_history(symbol, order):
        return [] if history is None else history(order)

    async def balance():
        return BalanceView(complete, lines or {})

    async def symbol_orders(symbol, since):
        return orders if orders is not None else _own_orders(venue)

    adapter = venue.adapter(read_daily_order=empty_history)
    adapter._read_balance = balance
    adapter._read_symbol_orders = symbol_orders
    return adapter


def _own_orders(venue):
    return [
        SymbolOrder(
            order["broker_order_id"], order["side"], "accepted", order["trade_day"]
        )
        for order in venue.orders.values()
    ]


def _line(**overrides):
    base = {
        "held_qty": D("3"),
        "avg_price": D("69800"),
        "today_buy_qty": D("0"),
        "prior_buy_qty": D("0"),
    }
    return BalanceLine(**(base | overrides))


@pytest.mark.asyncio
async def test_prior_day_buy_is_filled_by_the_balance_prior_day_buy_quantity():
    venue = _prior_day_venue()
    adapter = _balance_adapter(venue, lines={"005930": _line(prior_buy_qty=D("3"))})
    evidence = await adapter.evidence(**_REQUEST)
    assert (evidence.status, evidence.terminal, evidence.filled_qty) == (
        "FILLED",
        True,
        D("3"),
    )
    assert evidence.price == D("69800")  # position == fill: its own average
    assert evidence.basis == BALANCE_PROOF_BASIS


@pytest.mark.asyncio
async def test_balance_proof_uses_the_limit_price_when_the_position_is_larger():
    venue = _prior_day_venue()
    adapter = _balance_adapter(
        venue, lines={"005930": _line(held_qty=D("9"), prior_buy_qty=D("3"))}
    )
    evidence = await adapter.evidence(**_REQUEST)
    assert evidence.filled_qty == D("3")
    assert evidence.price == D("70000")


@pytest.mark.asyncio
async def test_prior_day_buy_with_no_position_and_no_sells_is_expired_zero():
    venue = _prior_day_venue()
    evidence = await _balance_adapter(venue, lines={}).evidence(**_REQUEST)
    assert (evidence.status, evidence.terminal, evidence.filled_qty) == (
        "EXPIRED",
        True,
        D("0"),
    )
    assert evidence.basis == BALANCE_PROOF_BASIS


@pytest.mark.asyncio
async def test_same_day_buy_is_filled_by_the_balance_today_buy_quantity():
    venue = KisVenue()
    venue.orders["cid"] = {
        "broker_order_id": "0000000001",
        "side": "buy",
        "qty": D("3"),
        "price": D("70000"),
        "status": "accepted",
        "lifecycle": "accepted",
        "filled": D("0"),
        "trade_day": NOW.astimezone(KST).date(),
    }
    full = await _balance_adapter(
        venue, lines={"005930": _line(today_buy_qty=D("3"))}
    ).evidence(**_REQUEST)
    assert (full.status, full.terminal, full.filled_qty) == ("FILLED", True, D("3"))
    part = await _balance_adapter(
        venue, lines={"005930": _line(held_qty=D("1"), today_buy_qty=D("1"))}
    ).evidence(**_REQUEST)
    assert (part.status, part.terminal, part.filled_qty) == (
        "PARTIALLY_FILLED",
        False,
        D("1"),
    )
    # nothing bought yet: still a plain working order, no evidence invented
    none = await _balance_adapter(venue, lines={}).evidence(**_REQUEST)
    assert (none.status, none.terminal, none.basis) == ("ACCEPTED", False, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "incomplete_balance",
        "second_order_same_day",
        "sell_order_since",
        "bought_more_than_ordered",
        "older_than_previous_session",
        "below_ledger_floor",
        "balance_read_fails",
    ],
)
async def test_balance_proof_is_refused_when_it_cannot_be_exact(case):
    venue = _prior_day_venue(ledger_filled="2" if case == "below_ledger_floor" else "0")
    day = venue.orders["cid"]["trade_day"]
    lines = {
        "005930": _line(prior_buy_qty=D("1" if case == "below_ledger_floor" else "3"))
    }
    orders = None
    complete = True
    if case == "incomplete_balance":
        complete = False
    elif case == "second_order_same_day":
        orders = [
            SymbolOrder("0000000001", "buy", "accepted", day),
            SymbolOrder("0000000002", "buy", "accepted", day),
        ]
    elif case == "sell_order_since":
        orders = [
            SymbolOrder("0000000001", "buy", "accepted", day),
            SymbolOrder("0000000009", "sell", "accepted", day),
        ]
    elif case == "bought_more_than_ordered":
        lines = {"005930": _line(prior_buy_qty=D("4"))}
    elif case == "older_than_previous_session":
        venue.orders["cid"]["trade_day"] = day - timedelta(days=5)
    adapter = _balance_adapter(venue, lines=lines, complete=complete, orders=orders)
    if case == "balance_read_fails":

        async def boom():
            raise RuntimeError("timeout")

        adapter._read_balance = boom
    with pytest.raises(KisMockFinalFillUnproven):
        await adapter.evidence(**_REQUEST)


@pytest.mark.asyncio
async def test_a_non_empty_history_that_does_not_match_never_falls_back_to_the_balance():
    venue = _prior_day_venue()
    adapter = _balance_adapter(
        venue,
        lines={"005930": _line(prior_buy_qty=D("3"))},
        history=lambda order: [_history_row(order, ord_qty="4")],
    )
    with pytest.raises(KisMockFinalFillUnproven):
        await adapter.evidence(**_REQUEST)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "now",
    [
        datetime(2026, 12, 3, 23, 30, tzinfo=UTC),  # 08:30 KST, session not open
        datetime(2026, 12, 4, 15, 10, tzinfo=UTC),  # Saturday 00:10 KST
    ],
)
async def test_balance_proof_is_refused_outside_an_opened_trading_session(now):
    venue = _prior_day_venue()
    venue.now = now
    venue.orders["cid"]["trade_day"] = datetime(2026, 12, 3).date()
    adapter = _balance_adapter(venue, lines={"005930": _line(prior_buy_qty=D("3"))})
    with pytest.raises(KisMockFinalFillUnproven):
        await adapter.evidence(**_REQUEST)


# ----- SELL balance proof, stale close, daily-read record (hk 8682) -----------

THURSDAY = datetime(2026, 12, 3, 2, 0, tzinfo=UTC)  # 11:00 KST, previous session
MONDAY = datetime(2026, 12, 7, 2, 0, tzinfo=UTC)  # two sessions after Thursday
ENTRY_NO, TARGET_NO = "0000000001", "0000000002"


def _journal_row(
    cid, side, status, *, order_no=None, filled="0", sent=THURSDAY, leg=None
):
    return SimpleNamespace(
        strategy_id="level_plan.level-plan-v2-rule-1",
        client_order_id=cid,
        symbol="005930",
        side=side,
        status=status,
        broker_order_id=order_no,
        meta={
            "executor": "level_plan_mock",
            "leg": leg or ("entry" if side == "buy" else "target"),
            "seq": 0,
            "filled_qty": filled,
            "recorded_at": sent.isoformat(),
        },
    )


def _proven_entry():
    return _journal_row("buy0", "buy", "filled", order_no=ENTRY_NO, filled="3")


def _sell_venue():
    venue = KisVenue()
    venue.orders["cid"] = {
        "broker_order_id": TARGET_NO,
        "side": "sell",
        "qty": D("3"),
        "price": D("75000"),
        "status": "accepted",
        "lifecycle": "accepted",
        "filled": D("0"),
        "trade_day": THURSDAY.astimezone(KST).date(),
    }
    return venue


def _sell_ledger():
    day = THURSDAY.astimezone(KST).date()
    return [
        SymbolOrder(ENTRY_NO, "buy", "accepted", day),
        SymbolOrder(TARGET_NO, "sell", "accepted", day),
    ]


def _sell_adapter(venue, *, journal=None, lines=None, orders=None, complete=True):
    adapter = _balance_adapter(
        venue,
        lines=lines,
        complete=complete,
        orders=_sell_ledger() if orders is None else orders,
    )
    adapter.observe_journal(
        journal
        if journal is not None
        else [
            _proven_entry(),
            _journal_row("cid", "sell", "accepted", order_no=TARGET_NO),
        ]
    )
    return adapter


_SELL = {
    "symbol": "005930",
    "side": "sell",
    "qty": D("3"),
    "price": D("75000"),
    "client_order_id": "cid",
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("held", "status", "filled"),
    [("0", "FILLED", "3"), ("1", "EXPIRED", "2"), ("3", "EXPIRED", "0")],
)
async def test_a_previous_session_sell_is_the_decrease_of_the_proven_position(
    held, status, filled
):
    lines = {} if held == "0" else {"005930": _line(held_qty=D(held))}
    lines = {
        symbol: _line(held_qty=line.held_qty, prior_sell_qty=D(filled))
        for symbol, line in lines.items()
    }
    evidence = await _sell_adapter(_sell_venue(), lines=lines).evidence(**_SELL)
    assert (evidence.status, evidence.terminal, evidence.filled_qty) == (
        status,
        True,
        D(filled),
    )
    assert evidence.basis == BALANCE_PROOF_BASIS
    # the balance states no sale price: the limit is the conservative one
    assert evidence.price == (D("75000") if D(filled) else None)


@pytest.mark.asyncio
async def test_a_same_day_sell_stays_working_until_the_position_drops():
    venue = _sell_venue()
    venue.orders["cid"]["trade_day"] = NOW.astimezone(KST).date()
    day = NOW.astimezone(KST).date()
    orders = [
        SymbolOrder(ENTRY_NO, "buy", "accepted", day),
        SymbolOrder(TARGET_NO, "sell", "accepted", day),
    ]
    journal = [
        _journal_row("buy0", "buy", "filled", order_no=ENTRY_NO, filled="3", sent=NOW),
        _journal_row("cid", "sell", "accepted", order_no=TARGET_NO, sent=NOW),
    ]
    unfilled = await _sell_adapter(
        venue, lines={"005930": _line()}, journal=journal, orders=orders
    ).evidence(**_SELL)
    assert (unfilled.status, unfilled.terminal, unfilled.basis) == (
        "ACCEPTED",
        False,
        None,
    )
    partial = await _sell_adapter(
        venue,
        lines={"005930": _line(held_qty=D("2"), today_sell_qty=D("1"))},
        journal=journal,
        orders=orders,
    ).evidence(**_SELL)
    assert (partial.status, partial.terminal, partial.filled_qty) == (
        "PARTIALLY_FILLED",
        False,
        D("1"),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "two_sells_same_day",
        "incomplete_balance",
        "balance_read_fails",
        "later_order",
        "unaccounted_order",
        "another_open_leg",
        "holding_above_the_proven_position",
        "decrease_above_the_order",
        "sold_column_disagrees",
        "sold_column_missing",
        "shares_the_executor_never_bought",
        "no_journal",
        "older_than_previous_session",
    ],
)
async def test_a_sell_balance_proof_is_refused_when_it_cannot_be_exact(case):
    venue = _sell_venue()
    day = venue.orders["cid"]["trade_day"]
    lines = {"005930": _line(held_qty=D("1"), prior_sell_qty=D("2"))}
    orders = _sell_ledger()
    journal = [
        _proven_entry(),
        _journal_row("cid", "sell", "accepted", order_no=TARGET_NO),
    ]
    complete = True
    if case == "two_sells_same_day":
        orders.append(SymbolOrder("0000000003", "sell", "accepted", day))
        journal.append(_journal_row("t0", "sell", "canceled", order_no="0000000003"))
    elif case == "incomplete_balance":
        complete = False
    elif case == "later_order":
        orders.append(
            SymbolOrder("0000000003", "buy", "accepted", day + timedelta(days=1))
        )
        journal.append(_journal_row("b1", "buy", "canceled", order_no="0000000003"))
    elif case == "unaccounted_order":
        orders.append(SymbolOrder("0000000003", "buy", "accepted", day))
    elif case == "another_open_leg":
        journal.append(_journal_row("other", "buy", "uncertain"))
    elif case == "holding_above_the_proven_position":
        lines = {"005930": _line(held_qty=D("4"), prior_sell_qty=D("0"))}
    elif case == "decrease_above_the_order":
        journal[0] = _journal_row(
            "buy0", "buy", "filled", order_no=ENTRY_NO, filled="9"
        )
    elif case == "sold_column_disagrees":
        lines = {"005930": _line(held_qty=D("1"), prior_sell_qty=D("1"))}
    elif case == "sold_column_missing":
        lines = {"005930": _line(held_qty=D("1"))}
    elif case == "shares_the_executor_never_bought":
        # all 3 sold, 2 older shares remain: the decrease alone would read 1
        lines = {"005930": _line(held_qty=D("2"), prior_sell_qty=D("3"))}
    elif case == "older_than_previous_session":
        venue.orders["cid"]["trade_day"] = day - timedelta(days=5)
        orders = [
            SymbolOrder(o.order_no, o.side, o.status, day - timedelta(days=5))
            for o in orders
        ]
    adapter = _sell_adapter(
        venue, journal=journal, lines=lines, orders=orders, complete=complete
    )
    if case == "no_journal":
        adapter.observe_journal([])
    if case == "balance_read_fails":

        async def boom():
            raise RuntimeError("timeout")

        adapter._read_balance = boom
    with pytest.raises(KisMockFinalFillUnproven):
        await adapter.evidence(**_SELL)


@pytest.mark.asyncio
async def test_a_sell_balance_proof_is_refused_before_the_session_opens():
    venue = _sell_venue()
    venue.now = datetime(2026, 12, 3, 23, 30, tzinfo=UTC)  # Friday 08:30 KST
    adapter = _sell_adapter(venue, lines={})
    with pytest.raises(KisMockFinalFillUnproven):
        await adapter.evidence(**_SELL)


def _unbound_adapter(
    *, side="buy", journal=None, lines=None, orders=(), history=None, complete=True
):
    """A leg whose send never produced an order number or a ledger row."""
    venue = KisVenue()
    venue.now = MONDAY

    async def read(symbol, order):
        if history is None:
            return DailyHistory([], "70070000")
        return history(order)

    async def balance():
        return BalanceView(complete, lines or {})

    async def symbol_orders(symbol, since):
        return list(orders)

    adapter = venue.adapter(read_daily_order=read)
    adapter._read_balance = balance
    adapter._read_symbol_orders = symbol_orders
    adapter.observe_journal(
        journal if journal is not None else [_journal_row("cid", side, "uncertain")]
    )
    return venue, adapter


@pytest.mark.asyncio
async def test_an_old_leg_without_a_trace_is_closed_unfilled_and_logged(caplog):
    _, adapter = _unbound_adapter()
    evidence = await adapter.evidence(**_REQUEST)
    assert (evidence.status, evidence.terminal, evidence.filled_qty) == (
        STALE_STATUS,
        True,
        D("0"),
    )
    assert evidence.basis == STALE_BASIS
    assert evidence.broker_order_id is None
    assert "closed unfilled (stale_no_evidence)" in caplog.text
    assert adapter.take_daily_read("cid") == {
        "msg_cd": "70070000",
        "rows": 0,
        "complete": True,
        "reason": "no_rows",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "before_session_open",
        "one_session_old",
        "incomplete_balance",
        "holding_differs",
        "unaccounted_sell",
        "open_opposite_leg",
        "matching_history_row",
        "no_journal",
        "shares_held_as_proven",
        "in_flight_sell",
        "executor_sell_with_a_fill",
    ],
)
async def test_a_stale_close_is_refused_when_the_leg_may_have_filled(case):
    kwargs: dict = {}
    journal = [_journal_row("cid", "buy", "uncertain")]
    if case == "incomplete_balance":
        kwargs["complete"] = False
    elif case == "holding_differs":
        kwargs["lines"] = {"005930": _line(held_qty=D("3"))}
    elif case == "shares_held_as_proven":
        # the holding equals the other arm's proven buy: it could still be ours
        journal.append(
            _journal_row("o", "buy", "filled", order_no=ENTRY_NO, filled="3")
        )
        kwargs["lines"] = {"005930": _line()}
    elif case == "in_flight_sell":
        kwargs["orders"] = [
            SymbolOrder("", "sell", SIGNAL_ONLY, MONDAY.date(), "another-client")
        ]
    elif case == "executor_sell_with_a_fill":
        journal += [
            _journal_row("o", "buy", "filled", order_no=ENTRY_NO, filled="3"),
            _journal_row("t", "sell", "filled", order_no=TARGET_NO, filled="3"),
        ]
        kwargs["orders"] = [
            SymbolOrder(TARGET_NO, "sell", "accepted", MONDAY.date(), "t")
        ]
    elif case == "unaccounted_sell":
        kwargs["orders"] = [
            SymbolOrder("0000000007", "sell", "accepted", MONDAY.date())
        ]
    elif case == "open_opposite_leg":
        journal.append(_journal_row("t", "sell", "uncertain"))
    elif case == "one_session_old":
        friday = datetime(2026, 12, 4, 2, 0, tzinfo=UTC)
        journal = [_journal_row("cid", "buy", "uncertain", sent=friday)]
    elif case == "matching_history_row":
        kwargs["history"] = lambda order: DailyHistory(
            [_history_row(order, odno="55", ord_qty="3")]
        )
    venue, adapter = _unbound_adapter(journal=journal, **kwargs)
    if case == "before_session_open":
        venue.now = datetime(2026, 12, 6, 23, 30, tzinfo=UTC)  # Monday 08:30 KST
    if case == "no_journal":
        adapter.observe_journal([])
    with pytest.raises(KisMockOrderNotFound):
        await adapter.evidence(**_REQUEST)


@pytest.mark.asyncio
async def test_a_failed_history_read_never_closes_a_stale_leg():
    def boom(order):
        exc = RuntimeError("incomplete")
        exc.msg_cd = "90020000"  # type: ignore[attr-defined]
        raise exc

    _, adapter = _unbound_adapter(history=boom)
    # the leg stays "not found", which the runner skips without dropping the
    # episode's other legs
    with pytest.raises(KisMockOrderNotFound):
        await adapter.evidence(**_REQUEST)
    assert adapter.take_daily_read("cid") == {
        "msg_cd": "90020000",
        "rows": None,
        "complete": False,
        "reason": "read_failed",
    }


@pytest.mark.asyncio
async def test_an_old_bound_leg_with_a_proven_partial_fill_stays_unproven():
    venue = _sell_venue()
    venue.orders["cid"]["filled"] = D("1")  # the ledger already shows a fill
    venue.now = MONDAY
    adapter = _sell_adapter(venue, lines={"005930": _line()})
    with pytest.raises(KisMockFinalFillUnproven):
        await adapter.evidence(**_SELL)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({}, "matched"),
        ({"ord_qty": "4"}, "identity_mismatch"),
        ({"odno": "9"}, "no_matching_row"),
    ],
)
async def test_each_daily_read_records_a_closed_reason(overrides, reason):
    venue = _prior_day_venue()

    async def history(symbol, order):
        return DailyHistory([_history_row(order, **overrides)], "MCA00000")

    adapter = venue.adapter(read_daily_order=history)
    try:
        await adapter.evidence(**_REQUEST)
    except KisMockFinalFillUnproven:
        pass
    assert adapter.take_daily_read("cid") == {
        "msg_cd": "MCA00000",
        "rows": 1,
        "complete": True,
        "reason": reason,
    }


@pytest.mark.asyncio
async def test_duplicate_rows_that_disagree_are_recorded_as_ambiguous():
    venue = _prior_day_venue()

    async def history(symbol, order):
        return [_history_row(order), _history_row(order, rmn_qty="0")]

    adapter = venue.adapter(read_daily_order=history)
    with pytest.raises(KisMockFinalFillUnproven):
        await adapter.evidence(**_REQUEST)
    assert adapter.take_daily_read("cid")["reason"] == "ambiguous_rows"


@pytest.mark.asyncio
async def test_the_production_daily_read_keeps_the_response_code(monkeypatch):
    from app.services.level_plan_mock_executor.kis_adapter import _KisMockReads

    class Client:
        async def inquire_daily_order_domestic(self, **kwargs):
            assert kwargs["is_mock"] is True and kwargs["require_complete"] is True
            kwargs["response_meta"]["msg_cd"] = "70070000"
            return []

    reads = _KisMockReads()
    reads._client = Client()
    order = MockOrderRow(
        "1", "accepted", "accepted", "buy", D("1"), D("100"), THURSDAY.date()
    )
    rows = await reads.daily_order("005930", order)
    assert (list(rows), rows.msg_cd) == ([], "70070000")


@pytest.mark.asyncio
async def test_a_fill_already_journaled_is_never_overwritten_by_a_stale_close():
    venue = _sell_venue()
    venue.now = MONDAY  # no ledger notice, but the journal proved one share
    adapter = _sell_adapter(
        venue,
        lines={"005930": _line()},
        journal=[
            _proven_entry(),
            _journal_row(
                "cid", "sell", "partially_filled", order_no=TARGET_NO, filled="1"
            ),
        ],
    )
    with pytest.raises(KisMockFinalFillUnproven):
        await adapter.evidence(**_SELL)


@pytest.mark.asyncio
async def test_shares_of_another_strategy_never_close_a_sold_target_as_unfilled():
    """Executor bought 3, someone else holds 3, the target sold ours."""
    venue = _sell_venue()
    venue.now = MONDAY
    adapter = _sell_adapter(venue, lines={"005930": _line()})
    with pytest.raises(KisMockFinalFillUnproven):
        await adapter.evidence(**_SELL)


@pytest.mark.asyncio
async def test_a_sell_without_an_order_number_is_never_closed_as_unfilled():
    _, adapter = _unbound_adapter(side="sell")
    with pytest.raises(KisMockOrderNotFound):
        await adapter.evidence(**(_REQUEST | {"side": "sell"}))


@pytest.mark.asyncio
async def test_an_order_sent_while_the_balance_is_read_blocks_the_proof():
    venue = _sell_venue()
    adapter = _sell_adapter(venue, lines={})
    competitor: list[SymbolOrder] = []
    day = venue.orders["cid"]["trade_day"]

    async def balance():
        # another client sends and fills while the balance is being read
        competitor.append(SymbolOrder("0000000007", "sell", "accepted", day))
        return BalanceView(True, {})

    async def symbol_orders(symbol, since):
        return _sell_ledger() + competitor

    adapter._read_balance = balance
    adapter._read_symbol_orders = symbol_orders
    with pytest.raises(KisMockFinalFillUnproven):
        await adapter.evidence(**_SELL)


@pytest.mark.asyncio
async def test_signals_of_settled_executor_legs_are_not_competitors():
    venue = _sell_venue()
    day = venue.orders["cid"]["trade_day"]
    adapter = _sell_adapter(
        venue,
        lines={},
        orders=[
            *_sell_ledger(),
            SymbolOrder("", "sell", SIGNAL_ONLY, day, "refused"),
        ],
        journal=[
            _proven_entry(),
            _journal_row("refused", "sell", "rejected"),
            _journal_row("cid", "sell", "accepted", order_no=TARGET_NO),
        ],
    )
    evidence = await adapter.evidence(**_SELL)
    assert (evidence.status, evidence.filled_qty) == ("FILLED", D("3"))


@pytest.mark.asyncio
async def test_the_production_order_view_adds_signals_without_a_ledger_row(
    monkeypatch,
):
    from app.core import db as core_db

    ledger = [("0000000001", "buy", "accepted", THURSDAY, "sent")]
    signals = [("buy", "2026-12-03", "sent"), ("sell", "2026-12-03", "in-flight")]
    results = iter([ledger, signals])

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

        async def execute(self, statement):
            rows = next(results)
            return SimpleNamespace(all=lambda: rows)

    monkeypatch.setattr(core_db, "AsyncSessionLocal", Session)
    found = await read_symbol_orders("005930", THURSDAY.date())

    assert [(o.order_no, o.side, o.status, o.correlation_id) for o in found] == [
        ("0000000001", "buy", "accepted", "sent"),
        ("", "sell", SIGNAL_ONLY, "in-flight"),
    ]
    assert merge_order_view([], found) == found


@pytest.mark.asyncio
async def test_a_journaled_partial_fill_is_never_lowered_by_a_later_pass():
    venue = _sell_venue()
    day = NOW.astimezone(KST).date()
    venue.orders["cid"]["trade_day"] = day
    adapter = _sell_adapter(
        venue,
        lines={"005930": _line(held_qty=D("2"), today_sell_qty=D("1"))},
        orders=[
            SymbolOrder(ENTRY_NO, "buy", "accepted", day),
            SymbolOrder(TARGET_NO, "sell", "accepted", day),
        ],
        journal=[
            _proven_entry(),
            _journal_row(
                "cid", "sell", "partially_filled", order_no=TARGET_NO, filled="1"
            ),
            # a second unsettled leg makes the balance proof unavailable
            _journal_row("other", "buy", "accepted", order_no="0000000009"),
        ],
    )
    evidence = await adapter.evidence(**_SELL)
    assert (evidence.status, evidence.filled_qty, evidence.terminal) == (
        "PARTIALLY_FILLED",
        D("1"),
        False,
    )


def _denied(*_args):
    request = httpx.Request("GET", "https://kis.invalid/balance")
    raise httpx.HTTPStatusError(
        "denied", request=request, response=httpx.Response(403, request=request)
    )


@pytest.mark.asyncio
async def test_a_control_status_on_the_balance_read_is_not_swallowed():
    _, adapter = _unbound_adapter()

    async def balance():
        _denied()

    adapter._read_balance = balance
    with pytest.raises(httpx.HTTPStatusError):
        await adapter.evidence(**_REQUEST)


@pytest.mark.asyncio
async def test_a_reused_order_number_on_another_day_is_not_the_old_unfilled_sell():
    """Somebody else's later sell carries the number of our cancelled target."""
    friday = (THURSDAY + timedelta(days=1)).astimezone(KST).date()
    _, adapter = _unbound_adapter(
        journal=[
            _journal_row("cid", "buy", "uncertain"),
            _journal_row("old-sell", "sell", "canceled", order_no="0000000009"),
        ],
        orders=[SymbolOrder("0000000009", "sell", "accepted", friday)],
    )
    with pytest.raises(KisMockOrderNotFound):
        await adapter.evidence(**_REQUEST)


@pytest.mark.asyncio
async def test_a_history_row_with_an_older_legs_number_may_be_this_leg():
    wednesday = THURSDAY - timedelta(days=1)
    _, adapter = _unbound_adapter(
        journal=[
            _journal_row("cid", "buy", "uncertain"),
            _journal_row(
                "old-buy", "buy", "canceled", order_no="0000000009", sent=wednesday
            ),
        ],
        history=lambda order: DailyHistory(
            [_history_row(order, odno="0000000009")], "20000000"
        ),
    )
    with pytest.raises(KisMockOrderNotFound):
        await adapter.evidence(**_REQUEST)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("complete", "daily_qty"), [(True, "1"), (False, "2"), (True, None)]
)
async def test_kis_stop_evidence_carries_broker_fill_time(
    monkeypatch, complete, daily_qty
):
    from contextlib import asynccontextmanager

    from app.core import db
    from app.services.level_plan_mock_executor.kis_adapter import read_mock_filled

    class FillSession:
        async def execute(self, statement):
            assert "sum(" not in str(statement).lower()
            first = (D("1"), D("70000"), "websocket", broker_time, "broker_fill_time")
            if complete:
                return [first, first]
            return [
                first,
                (
                    D("1"),
                    D("70000"),
                    "websocket",
                    venue.now - timedelta(minutes=3),
                    "observed_at",
                ),
            ]

    @asynccontextmanager
    async def fill_session():
        yield FillSession()

    async def read_order(_client_id):
        return MockOrderRow(
            broker_order_id="000123",
            status="accepted",
            lifecycle_state="accepted",
            side="sell",
            quantity=D("2"),
            price=D("70000"),
            trade_day=venue.now.astimezone(KST).date(),
        )

    venue = KisVenue()
    broker_time = venue.now - timedelta(minutes=2)
    monkeypatch.setattr(db, "AsyncSessionLocal", fill_session)

    async def read_daily(symbol, row):
        if daily_qty is None:
            return []
        return [
            {
                "odno": row.broker_order_id,
                "ord_dt": row.trade_day.strftime("%Y%m%d"),
                "pdno": symbol,
                "sll_buy_dvsn_cd": "01",
                "ord_qty": "2",
                "ord_unpr": "70000",
                "tot_ccld_qty": daily_qty,
                "avg_prvs": "70000",
                "rmn_qty": str(D("2") - D(daily_qty)),
            }
        ]

    adapter = venue.adapter(read_daily_order=read_daily)
    adapter._read_order = read_order
    adapter._read_filled = read_mock_filled
    result = await adapter.evidence(
        symbol="005930",
        side="sell",
        qty=D("2"),
        price=D("70000"),
        client_order_id="lpm-s0-0123456789abcdef012345",
    )
    assert result.filled_qty == D(daily_qty or "1")
    assert result.first_fill_at == (broker_time if complete and daily_qty else None)
