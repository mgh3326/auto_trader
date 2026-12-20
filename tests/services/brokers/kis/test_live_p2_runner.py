from datetime import datetime
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from app.services import kis_live_p2_runner as runner
from app.services.kis_live_p2_dispatch import GATE
from app.services.kis_live_p2_evidence import KST
from app.services.kis_live_p2_journal import PilotJournal
from app.services.pilot_safety.journal_pnl import p7_ledger
from tests.services.brokers.kis.test_live_p2_journal import FakeDatabase, FakeSession

_NOW = datetime(2026, 12, 1, 8, 1, 1, tzinfo=KST)
_EXPECTED_SYMBOLS = (
    "005930",
    "000270",
    "000660",
    "005380",
    "012450",
    "035420",
    "042700",
    "068270",
    "105560",
    "373220",
)


def test_p2_schedule_uses_decision_symbols_and_price_cap():
    assert runner.SYMBOLS == _EXPECTED_SYMBOLS
    assert runner.PRICE_CAP == 1_500_000


def test_book_price_accepts_prices_through_cap_and_rejects_above_it():
    at_cap = {
        "bid": "1499900",
        "ask": "1500000",
        "bid_size": "1",
        "ask_size": "1",
        "provider_time": "080101",
        "provider_date": "20261201",
    }
    over_cap = {**at_cap, "ask": "1500001"}

    assert runner._book_price(at_cap, _NOW, "ask") == 1_500_000
    with pytest.raises(ValueError, match="price cap"):
        runner._book_price(over_cap, _NOW, "ask")


@pytest.mark.asyncio
@pytest.mark.parametrize("unreadable", [False, True], ids=["empty", "read_failure"])
async def test_p2_shared_check_distinguishes_empty_and_unreadable_p7(
    monkeypatch, unreadable
):
    execute = FakeSession.execute

    async def execute_with_p7_failure(self, sql, params=None):
        if unreadable and "FROM review.binance_spot_pilot_events" in str(sql):
            raise RuntimeError("P7 journal unavailable")
        return await execute(self, sql, params)

    monkeypatch.setattr(FakeSession, "execute", execute_with_p7_failure)
    journal = PilotJournal(session_factory=FakeDatabase().session)
    async with journal._transaction() as session:
        ledger = await p7_ledger(session)

    assert ledger.currency == "USDT"
    assert ledger.realized == (None if unreadable else Decimal(0))
    assert ledger.unknown_reasons == (
        ("p7_journal_unreadable:RuntimeError",) if unreadable else ()
    )
    assert await journal.global_kill_blocked() is unreadable


@pytest.mark.asyncio
async def test_new_symbol_still_requires_runtime_nxt_eligibility(monkeypatch):
    symbol = "373220"
    monkeypatch.setenv(GATE, "true")
    monkeypatch.setattr(runner.broker, "configured_account_reference", lambda: "a" * 64)
    monkeypatch.setattr(
        runner.broker, "active_session", AsyncMock(return_value="nxt_premarket")
    )
    eligibility = AsyncMock(return_value=False)
    monkeypatch.setattr(runner.broker, "nxt_eligible", eligibility)
    journal = PilotJournal(session_factory=FakeDatabase().session)

    result = await runner.run_once(
        journal, session="nxt_pre", symbol=symbol, confirm=True, clock=lambda: _NOW
    )

    assert result["status"] == "nxt_ineligible"
    eligibility.assert_awaited_once_with(symbol, _NOW)


@pytest.mark.asyncio
async def test_dry_run_does_not_read_the_database_or_broker():
    result = await runner.run_once(
        PilotJournal(), session="nxt_pre", symbol="005930", clock=lambda: _NOW
    )
    assert result["mode"] == "dry_run"
    assert result["quantity"] == runner.QUANTITY_RULE
    assert "1000000 KRW" in result["quantity"] and "min 1 share" in result["quantity"]
    assert result["krx_after_market"] == "unsupported_by_documented_api"


async def _round_trip(monkeypatch, *, bid: str, ask: str, symbol: str = "000270"):
    monkeypatch.setenv(GATE, "true")
    monkeypatch.setattr(runner.broker, "configured_account_reference", lambda: "a" * 64)
    journal = PilotJournal(session_factory=FakeDatabase().session)
    monkeypatch.setattr(
        runner.broker, "active_session", AsyncMock(return_value="nxt_premarket")
    )
    monkeypatch.setattr(runner.broker, "nxt_eligible", AsyncMock(return_value=True))
    monkeypatch.setattr(
        runner.broker,
        "nxt_book",
        AsyncMock(
            return_value={
                "bid": bid,
                "ask": ask,
                "bid_size": "2",
                "ask_size": "1",
                "provider_time": "080101",
                "provider_date": "20261201",
            }
        ),
    )
    monkeypatch.setattr(
        runner.broker, "ensure_order_ledger", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        runner.broker, "recorded_fill_details", AsyncMock(return_value={})
    )
    rows = []
    submitted = []

    async def fake_submit(**kwargs):
        await kwargs["before_send"]()
        submitted.append(kwargs)
        odno = f"{len(rows) + 1:010}"
        price = str(kwargs["price"])
        quantity = str(kwargs["quantity"])
        rows.append(
            {
                "ord_dt": "20261201",
                "ord_tmd": "080101",
                "odno": odno,
                "ord_gno_brno": "99999",
                "pdno": kwargs["symbol"],
                "sll_buy_dvsn_cd": "02" if kwargs["side"] == "buy" else "01",
                "ord_dvsn_cd": "00",
                "ord_qty": quantity,
                "ord_unpr": price,
                "excg_id_dvsn_cd": "NXT",
                "tot_ccld_qty": quantity,
                "rmn_qty": "0",
                "avg_prvs": price,
                "tot_ccld_amt": str(int(price) * int(quantity)),
            }
        )
        return {
            "order_id": odno,
            "krx_fwdg_ord_orgno": "99999",
            "broker_status": "accepted",
            "confirmed_accepted": True,
        }

    monkeypatch.setattr(runner.broker, "submit", fake_submit)
    monkeypatch.setattr(runner.broker, "daily_orders", AsyncMock(return_value=rows))
    result = await runner.run_once(
        journal, session="nxt_pre", symbol=symbol, confirm=True, clock=lambda: _NOW
    )
    return result, await journal.snapshot(_NOW), submitted


@pytest.mark.asyncio
async def test_confirmed_round_trip_journals_only_broker_evidenced_fills(monkeypatch):
    result, state, submitted = await _round_trip(
        monkeypatch, bid="1499900", ask="1500000"
    )
    assert result["status"] == "filled"
    assert state.orders_today == 2
    assert state.pending == ()
    filled = [event.payload for event in state.events if event.kind == "filled"]
    assert [event["side"] for event in filled] == ["buy", "sell"]
    claims = [event.payload for event in state.events if event.kind == "claim"]
    assert [event["price"] for event in claims] == [1_500_000, 1_499_900]
    assert all(event["fill_time"] == "[unverified]" for event in filled)
    assert all(event["cost_basis"] == "reserved_upper_bound" for event in filled)
    # A share priced above the 1,000,000 KRW target is still one whole share.
    assert [item["quantity"] for item in submitted] == [1, 1]
    assert [event["quantity"] for event in filled] == [1, 1]


@pytest.mark.asyncio
async def test_cheap_share_round_trip_buys_by_notional_and_sells_the_entry_quantity(
    monkeypatch,
):
    result, state, submitted = await _round_trip(
        monkeypatch, bid="50000", ask="50100", symbol="005930"
    )
    assert result["status"] == "filled"
    claims = [event.payload for event in state.events if event.kind == "claim"]
    buy_price, sell_price = (claim["price"] for claim in claims)
    assert [claim["side"] for claim in claims] == ["buy", "sell"]
    expected = 1_000_000 // buy_price
    assert expected >= 19 and sell_price == 50_000
    # The buy follows floor(1,000,000 / price); the sell sells that proven
    # quantity even though the sell price alone would size differently.
    assert [item["quantity"] for item in submitted] == [expected, expected]
    assert [claim["quantity"] for claim in claims] == [expected, expected]
    filled = [event.payload for event in state.events if event.kind == "filled"]
    assert [event["quantity"] for event in filled] == [expected, expected]
    assert (
        Decimal(filled[1]["gross_realized_pnl"]) == (sell_price - buy_price) * expected
    )


@pytest.mark.asyncio
async def test_recovery_retries_before_cancel_cutoff_after_transient_lookup(
    monkeypatch,
):
    from datetime import timedelta

    monkeypatch.setenv(GATE, "true")
    monkeypatch.setattr(runner.broker, "configured_account_reference", lambda: "a" * 64)
    journal = PilotJournal(session_factory=FakeDatabase().session)
    await journal.claim(
        "pending",
        _NOW,
        {
            "symbol": "005930",
            "side": "buy",
            "price": 70000,
            "quantity": 14,
            "session": "nxt_pre",
            "account_ref": "a" * 64,
        },
    )
    now = _NOW.replace(minute=40)
    seen = []

    async def recover(*args, **kwargs):
        seen.append(now)
        return "unresolved" if len(seen) == 1 else "cancelled"

    async def sleep(seconds):
        nonlocal now
        now += timedelta(seconds=seconds)

    check = AsyncMock(return_value=False)
    monkeypatch.setattr(journal, "global_kill_blocked", check)
    monkeypatch.setattr(runner, "recover_leg", recover)
    await runner.run_once(
        journal,
        session="nxt_pre",
        symbol="005930",
        confirm=True,
        clock=lambda: now,
        sleep=sleep,
    )
    assert seen[1] - seen[0] == timedelta(seconds=10)
    check.assert_not_awaited()


@pytest.mark.asyncio
async def test_blocked_marketable_buy_is_observation_only(monkeypatch):
    monkeypatch.setenv(GATE, "true")
    monkeypatch.setattr(runner.broker, "configured_account_reference", lambda: "a" * 64)
    journal = PilotJournal(session_factory=FakeDatabase().session)
    symbol = runner.SYMBOLS[_NOW.date().toordinal() % 2]
    monkeypatch.setattr(
        runner.broker, "active_session", AsyncMock(return_value="nxt_premarket")
    )
    monkeypatch.setattr(runner.broker, "nxt_eligible", AsyncMock(return_value=True))
    book = {
        "bid": "70000",
        "ask": "70100",
        "bid_size": "2",
        "ask_size": "1",
        "provider_time": "080101",
        "provider_date": "20261201",
        "last_trade": "70000",
    }
    monkeypatch.setattr(runner.broker, "nxt_book", AsyncMock(return_value=book))
    monkeypatch.setattr(
        runner.broker,
        "submit",
        AsyncMock(
            return_value={
                "reason": "blocked_by_buy_ceiling",
                "ceiling_reference": "70050",
            }
        ),
    )
    result = await runner.run_once(
        journal, session="nxt_pre", symbol=symbol, confirm=True, clock=lambda: _NOW
    )
    assert result["status"] == "blocked_by_buy_ceiling"
    state = await journal.snapshot(_NOW)
    assert state.orders_today == 0 and not state.pending
    assert state.events[0].payload["book"] == book
    assert state.events[0].payload["last_trade"] == "70000"


@pytest.mark.asyncio
async def test_pending_claim_is_recovered_after_a_same_signal_ceiling_observation(
    monkeypatch,
):
    monkeypatch.setenv(GATE, "true")
    monkeypatch.setattr(runner.broker, "configured_account_reference", lambda: "a" * 64)
    journal = PilotJournal(session_factory=FakeDatabase().session)
    signal = "p2-20261201-nxt_pre-005930-buy"
    await journal.observe_buy_ceiling(
        signal, _NOW, {"reason": "blocked_by_buy_ceiling"}
    )
    await journal.claim(
        signal,
        _NOW,
        {
            "symbol": "005930",
            "side": "buy",
            "price": 70000,
            "quantity": 14,
            "session": "nxt_pre",
            "account_ref": "a" * 64,
        },
    )
    await journal.append(
        signal, "ack", _NOW, {"order_no": "0000000001", "branch_no": "99999"}
    )
    history = AsyncMock(
        return_value=[
            {
                "pdno": "005930",
                "sll_buy_dvsn_cd": "02",
                "ord_dvsn_cd": "00",
                "ord_qty": "14",
                "ord_unpr": "70000",
                "excg_id_dvsn_cd": "NXT",
                "ord_dt": "20261201",
                "ord_tmd": "080101",
                "odno": "0000000001",
                "ord_gno_brno": "99999",
                "tot_ccld_qty": "0",
                "rmn_qty": "0",
                "cnc_cfrm_qty": "14",
            }
        ]
    )
    monkeypatch.setattr(runner.broker, "daily_orders", history)
    monkeypatch.setattr(
        runner.broker, "ensure_order_ledger", AsyncMock(return_value=True)
    )
    result = await runner.run_once(
        journal, session="nxt_pre", symbol="005930", confirm=True, clock=lambda: _NOW
    )
    assert result == {"status": "cancelled", "signal_id": signal}
    history.assert_awaited_once()
    assert not (await journal.snapshot(_NOW)).pending


@pytest.mark.asyncio
@pytest.mark.parametrize("attribute", ["P2_PRICE_CAP", "PRICE_CAP"])
async def test_locked_limits_check_rejects_a_changed_price_cap(monkeypatch, attribute):
    monkeypatch.setenv(GATE, "true")
    monkeypatch.setattr(runner, attribute, 1_500_001)
    with pytest.raises(RuntimeError, match="locked limits"):
        await runner.run_once(
            PilotJournal(),
            session="nxt_pre",
            symbol="005930",
            confirm=True,
            clock=lambda: _NOW,
        )


@pytest.mark.asyncio
async def test_partial_fill_unresolved_alerts_once_across_repeated_reads(monkeypatch):
    import asyncio
    from datetime import timedelta

    from app.services.pilot_safety import alerts

    monkeypatch.setenv(GATE, "true")
    monkeypatch.setattr(runner.broker, "configured_account_reference", lambda: "a" * 64)
    journal = PilotJournal(session_factory=FakeDatabase().session)
    await journal.claim(
        "sig",
        _NOW,
        {
            "symbol": "005930",
            "side": "buy",
            "price": 70000,
            "quantity": 14,
            "session": "nxt_pre",
            "account_ref": "a" * 64,
        },
    )
    now = _NOW.replace(minute=49, second=50)
    reads = []

    async def recover(*args, **kwargs):
        reads.append(now)
        return "unresolved_partial_fill"

    async def sleep(seconds):
        nonlocal now
        now += timedelta(seconds=seconds)

    monkeypatch.setattr(journal, "global_kill_blocked", AsyncMock(return_value=False))
    monkeypatch.setattr(runner, "recover_leg", recover)
    monkeypatch.setattr(
        alerts, "_configured_webhook", lambda: "https://example.test/wh"
    )
    sent = []

    async def send(webhook, embed):
        sent.append(embed)

    monkeypatch.setattr(alerts, "_send", send)
    backup = set(alerts._sent)
    alerts._sent.clear()
    try:
        result = await runner.run_once(
            journal,
            session="nxt_pre",
            symbol="005930",
            confirm=True,
            clock=lambda: now,
            sleep=sleep,
        )
        await alerts.finish_alerts(asyncio.sleep(0))
    finally:
        alerts._sent.clear()
        alerts._sent.update(backup)
    assert len(reads) == 2
    assert len(sent) == 1
    assert result["status"] == "unresolved_partial_fill"
