"""Without --level-plan-id the P2 buy claim payload is the pre-hk-8213 shape."""

from datetime import datetime
from unittest.mock import AsyncMock

import pytest

from app.services import kis_live_p2_runner as runner
from app.services.kis_live_p2_dispatch import GATE
from app.services.kis_live_p2_evidence import KST
from app.services.kis_live_p2_journal import PilotJournal
from tests.services.brokers.kis.test_live_p2_journal import FakeDatabase

_NOW = datetime(2026, 12, 1, 8, 1, 1, tzinfo=KST)
_BOOK = {
    "bid": "1499900",
    "ask": "1500000",
    "bid_size": "2",
    "ask_size": "1",
    "provider_time": "080101",
    "provider_date": "20261201",
}


@pytest.mark.asyncio
async def test_no_flag_buy_claim_payload_is_byte_identical(monkeypatch):
    monkeypatch.setenv(GATE, "true")
    monkeypatch.setattr(runner.broker, "configured_account_reference", lambda: "a" * 64)
    monkeypatch.setattr(
        runner.broker, "active_session", AsyncMock(return_value="nxt_premarket")
    )
    monkeypatch.setattr(runner.broker, "nxt_eligible", AsyncMock(return_value=True))
    monkeypatch.setattr(runner.broker, "nxt_book", AsyncMock(return_value=_BOOK))
    monkeypatch.setattr(
        runner.broker, "ensure_order_ledger", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        runner.broker, "recorded_fill_details", AsyncMock(return_value={})
    )
    rows = []

    async def fake_submit(**kwargs):
        await kwargs["before_send"]()
        odno = f"{len(rows) + 1:010}"
        price = str(kwargs["price"])
        rows.append(
            {
                "ord_dt": "20261201",
                "ord_tmd": "080101",
                "odno": odno,
                "ord_gno_brno": "99999",
                "pdno": kwargs["symbol"],
                "sll_buy_dvsn_cd": "02" if kwargs["side"] == "buy" else "01",
                "ord_dvsn_cd": "00",
                "ord_qty": "1",
                "ord_unpr": price,
                "excg_id_dvsn_cd": "NXT",
                "tot_ccld_qty": "1",
                "rmn_qty": "0",
                "avg_prvs": price,
                "tot_ccld_amt": price,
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
    journal = PilotJournal(session_factory=FakeDatabase().session)
    result = await runner.run_once(
        journal, session="nxt_pre", symbol="000270", confirm=True, clock=lambda: _NOW
    )
    assert result["status"] == "filled"
    state = await journal.snapshot(_NOW)
    buy_claim = next(
        e.payload for e in state.events if e.kind == "claim" and "-buy" in e.signal_id
    )
    assert buy_claim == {
        "symbol": "000270",
        "account_ref": "a" * 64,
        "side": "buy",
        "price": 1_500_000,
        "quantity": 1,
        "session": "nxt_pre",
        "venue": "NXT",
        "book": _BOOK,
        "entry_signal_id": None,
        "entry_price": None,
    }
