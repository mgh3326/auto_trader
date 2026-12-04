"""hk 8457: claim origin marker and the P2 envelope enforced at claim admission."""

from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.services import kis_live_p2_runner as runner
from app.services.kis_live_p2_dispatch import GATE
from app.services.kis_live_p2_evidence import KST
from app.services.kis_live_p2_journal import (
    PilotJournal,
    PilotJournalBlocked,
    claim_origin,
)
from app.services.kis_live_p2_limits import P2_SYMBOLS
from tests.services.brokers.kis.test_live_p2_journal import ACK, BUY, FakeDatabase

NOW = datetime(2026, 12, 1, 8, 1, tzinfo=KST)
ORIGINS = ({}, {"origin": "e1"})
_BOOK = {
    "bid": "199900",
    "ask": "200000",
    "bid_size": "2",
    "ask_size": "1",
    "provider_time": "080101",
    "provider_date": "20261201",
}

pytestmark = pytest.mark.asyncio


def _journal():
    db = FakeDatabase()
    return PilotJournal(session_factory=db.session), db


async def _open_entry(journal, signal="entry", origin=None):
    payload = BUY | ({"origin": origin} if origin else {})
    await journal.claim(signal, NOW, payload)
    await journal.append(signal, "ack", NOW, ACK)
    await journal.append(
        signal, "filled", NOW, {"side": "buy", "fill_price": 200_000, "quantity": 5}
    )


async def test_runner_reads_the_one_symbol_definition():
    assert runner.SYMBOLS is P2_SYMBOLS


async def test_missing_origin_reads_as_p2_runner_and_unknown_origin_is_refused():
    assert claim_origin({}) == "p2_runner"
    journal, db = _journal()
    with pytest.raises(ValueError, match="unknown origin"):
        await journal.claim("x", NOW, BUY | {"origin": "manual"})
    assert db.rows == []
    await journal.claim("y", NOW, BUY)
    assert "origin" not in db.rows[0][3]


@pytest.mark.parametrize("origin", ORIGINS)
@pytest.mark.parametrize(
    ("at", "overrides", "match"),
    [
        (NOW, {"symbol": "123456"}, "fixed P2 list"),
        (datetime(2027, 1, 4, 8, 1, tzinfo=KST), {}, "period has ended"),
        (datetime(2026, 12, 1, 8, 35, tzinfo=KST), {}, "new-order window"),
        (datetime(2026, 12, 1, 7, 59, tzinfo=KST), {}, "new-order window"),
    ],
)
async def test_envelope_refuses_before_any_write(origin, at, overrides, match):
    journal, db = _journal()
    with pytest.raises(PilotJournalBlocked, match=match):
        await journal.claim("x", at, BUY | overrides | origin)
    assert db.rows == []


@pytest.mark.parametrize("origin", ORIGINS)
async def test_sell_after_buy_cutoff_is_not_held_to_the_new_order_window(origin):
    journal, _ = _journal()
    await _open_entry(journal, origin=origin.get("origin"))
    late = datetime(2026, 12, 1, 8, 40, tzinfo=KST)
    sell = (
        BUY
        | origin
        | {
            "side": "sell",
            "entry_signal_id": "entry",
            "entry_price": 200_000,
        }
    )
    await journal.claim("exit", late, sell)


async def test_sell_naming_another_origins_entry_is_refused():
    journal, db = _journal()
    await _open_entry(journal, origin="e1")
    before = len(db.rows)
    sell = BUY | {"side": "sell", "entry_signal_id": "entry", "entry_price": 200_000}
    with pytest.raises(PilotJournalBlocked, match="open filled pilot entry"):
        await journal.claim("exit", NOW, sell)
    with pytest.raises(PilotJournalBlocked, match="open filled pilot entry"):
        await journal.claim(
            "exit2",
            NOW,
            BUY
            | {"origin": "e1"}
            | {
                "side": "sell",
                "entry_signal_id": "nope",
                "entry_price": 200_000,
            },
        )
    assert len(db.rows) == before


async def test_open_e1_entry_blocks_a_p2_buy():
    journal, _ = _journal()
    await _open_entry(journal, origin="e1")
    with pytest.raises(PilotJournalBlocked, match="open position"):
        await journal.claim(
            "p2buy", NOW, BUY | {"symbol": "000270", "price": 100_000, "quantity": 10}
        )


def _patch_broker(monkeypatch):
    monkeypatch.setenv(GATE, "true")
    monkeypatch.setattr(runner.broker, "configured_account_reference", lambda: "a" * 64)
    monkeypatch.setattr(
        runner.broker, "active_session", AsyncMock(return_value="nxt_premarket")
    )
    monkeypatch.setattr(runner.broker, "nxt_eligible", AsyncMock(return_value=True))
    monkeypatch.setattr(runner.broker, "nxt_book", AsyncMock(return_value=_BOOK))
    monkeypatch.setattr(
        runner.broker, "recorded_fill_details", AsyncMock(return_value={})
    )
    submit = MagicMock()

    async def fake_submit(**kwargs):
        submit(**kwargs)
        await kwargs["before_send"]()
        return {}

    monkeypatch.setattr(runner.broker, "submit", fake_submit)
    cancel = AsyncMock()
    monkeypatch.setattr(runner, "recover_leg", cancel)
    return submit, cancel


async def test_runner_never_exits_an_e1_entry_and_its_buy_is_blocked(monkeypatch):
    submit, recover = _patch_broker(monkeypatch)
    journal, db = _journal()
    await _open_entry(journal, origin="e1")
    before = len(db.rows)
    clock = lambda: datetime(2026, 12, 1, 8, 1, 1, tzinfo=KST)  # noqa: E731
    with pytest.raises(PilotJournalBlocked, match="open position"):
        await runner.run_once(
            journal, session="nxt_pre", symbol="005930", confirm=True, clock=clock
        )
    assert [call.kwargs["side"] for call in submit.call_args_list] == ["buy"]
    assert len(db.rows) == before
    recover.assert_not_awaited()


async def test_runner_never_recovers_or_cancels_an_e1_leg(monkeypatch):
    _, recover = _patch_broker(monkeypatch)
    journal, db = _journal()
    await journal.claim("e1-leg", NOW, BUY | {"origin": "e1"})
    await journal.append("e1-leg", "ack", NOW, ACK)
    before = len(db.rows)
    result = await runner.run_once(
        journal,
        session="nxt_pre",
        symbol="005930",
        confirm=True,
        clock=lambda: datetime(2026, 12, 1, 8, 40, tzinfo=KST),
    )
    assert result == {
        "status": "pending_on_other_origin",
        "signal_id": "e1-leg",
        "origin": "e1",
    }
    recover.assert_not_awaited()
    assert len(db.rows) == before
