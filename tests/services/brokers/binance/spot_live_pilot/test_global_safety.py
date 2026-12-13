"""P7 uses the unmodified shared safety evaluator and separate evidence reads."""

import sys
from decimal import Decimal
from types import ModuleType

import pytest

from app.services.pilot_safety import check
from app.services.pilot_safety.journal_pnl import OpenLot, PilotLedger

pytestmark = pytest.mark.asyncio


class Session:
    begin_nested = True


def ledger(pilot, amount="0", *, lots=()):
    currency = "USD" if pilot == "p6" else "USDT" if pilot in {"p4", "p7"} else "KRW"
    return PilotLedger(pilot, Decimal(amount), currency, open_lots=lots)


@pytest.fixture
def evaluator(monkeypatch):
    state = {
        "ledgers": (),
        "kills": [],
        "proofs": [],
        "pilots": None,
        "funding_calls": [],
        "funding_ok": True,
        "fx_calls": 0,
        "fx_ok": True,
    }

    async def global_state(_session):
        return {"killed": False}

    async def watermark(_session):
        return (1, 2, 3, 4)

    async def ledgers(_session, *, pilots, p4_fingerprint):
        state["pilots"] = pilots
        assert p4_fingerprint is None
        return state["ledgers"]

    async def persist(_session, *, pilot, details, commit):
        state["kills"].append((pilot, details, commit))
        return True

    async def funding(symbol, through):
        state["funding_calls"].append((symbol, through))
        return state["funding_ok"]

    async def fx():
        state["fx_calls"] += 1
        if not state["fx_ok"]:
            raise RuntimeError("synthetic missing rate")
        return 1400

    fake_fx = ModuleType("app.services.exchange_rate_service")
    fake_fx.get_usd_krw_rate = fx
    monkeypatch.setitem(sys.modules, "app.services.exchange_rate_service", fake_fx)
    monkeypatch.setattr(check, "read_global_kill_state", global_state)
    monkeypatch.setattr(check, "journal_watermark", watermark)
    monkeypatch.setattr(check, "read_ledgers", ledgers)
    monkeypatch.setattr(check, "persist_kill", persist)
    monkeypatch.setattr(check, "p4_funding_covered", funding)
    monkeypatch.setattr(check, "set_entry_proof", state["proofs"].append)
    return state


async def test_four_ledger_loss_latches_shared_kill(evaluator):
    evaluator["ledgers"] = (
        ledger("p2", "-1000000"),
        ledger("p4"),
        ledger("p5"),
        ledger("p6"),
    )
    result = await check.check_global_kill(Session(), pilot="p7", usd_krw=None)
    assert result.blocked and result.reason == "global_loss_kill"
    assert evaluator["pilots"] == ("p2", "p4", "p5", "p6", "p7")
    assert evaluator["kills"][0][0] == "p7"
    assert evaluator["kills"][0][1]["total_krw"] == "-1000000"


async def test_p7_lifetime_loss_contributes_to_shared_limit(evaluator):
    evaluator["ledgers"] = (
        ledger("p2", "-999900"),
        ledger("p4"),
        ledger("p5"),
        ledger("p6"),
        ledger("p7", "-30"),
    )
    result = await check.check_global_kill(Session(), pilot="p2", usd_krw=None)
    assert result.blocked and evaluator["kills"][0][1]["total_krw"] == "-1041900"


async def test_unknown_p7_realized_fee_evidence_latches_existing_global_kill(evaluator):
    evaluator["ledgers"] = (
        ledger("p2"),
        ledger("p4"),
        ledger("p5"),
        ledger("p6"),
        PilotLedger("p7", None, "USDT", unknown_reasons=("p7_realized_unknown",)),
    )
    result = await check.check_global_kill(Session(), pilot="p4", usd_krw=None)
    assert (
        result.blocked
        and "p7_realized_unknown" in evaluator["kills"][0][1]["unknown_reasons"]
    )


@pytest.mark.parametrize("commit", [True, False])
async def test_watermark_read_failure_uses_existing_unknown_kill(
    evaluator, monkeypatch, commit
):
    async def unavailable(_session):
        raise RuntimeError("synthetic watermark SELECT failure")

    monkeypatch.setattr(check, "journal_watermark", unavailable)
    evaluator["ledgers"] = (
        ledger("p2"),
        ledger("p4"),
        ledger("p5"),
        ledger("p6"),
        ledger("p7"),
    )
    result = await check.check_global_kill(
        Session(), pilot="p2", usd_krw=None, commit_kill=commit
    )
    assert result.blocked and result.reason == "global_loss_kill"
    assert evaluator["kills"][0][1]["unknown_reasons"] == [
        "shared_watermark_unreadable"
    ]
    assert evaluator["kills"][0][2] is commit
    assert evaluator["proofs"] == [None]


async def test_watermark_and_kill_write_failure_never_approves_entry(
    evaluator, monkeypatch
):
    async def unavailable(_session):
        raise RuntimeError("synthetic watermark SELECT failure")

    async def failed_kill(*_args, **_kwargs):
        raise RuntimeError("synthetic kill write failure")

    monkeypatch.setattr(check, "journal_watermark", unavailable)
    monkeypatch.setattr(check, "persist_kill", failed_kill)
    evaluator["ledgers"] = (
        ledger("p2"),
        ledger("p4"),
        ledger("p5"),
        ledger("p6"),
        ledger("p7"),
    )
    with pytest.raises(RuntimeError, match="kill write failure"):
        await check.check_global_kill(Session(), pilot="p2", usd_krw=None)
    assert evaluator["proofs"] == [None]


async def test_shared_evidence_services_take_no_p7_key_and_establish_watermark(
    evaluator,
):
    lot = OpenLot("p4", "binance_usdm", "BTCUSDT", Decimal("1"), Decimal("100"), "USDT")
    evaluator["ledgers"] = (
        ledger("p2"),
        ledger("p4", "-1", lots=(lot,)),
        ledger("p5"),
        ledger("p6"),
    )
    result = await check.check_global_kill(Session(), pilot="p7", usd_krw=None)
    assert not result.blocked and evaluator["proofs"][-1] == (1, 2, 3, 4)
    assert evaluator["fx_calls"] == 1 and evaluator["funding_calls"] == [
        ("BTCUSDT", None)
    ]
    assert not evaluator["kills"]


@pytest.mark.parametrize("missing", ["fx", "funding"])
async def test_missing_shared_evidence_preserves_existing_latch_rule(
    evaluator, missing
):
    lot = OpenLot("p4", "binance_usdm", "BTCUSDT", Decimal("1"), Decimal("100"), "USDT")
    evaluator["ledgers"] = (
        ledger("p2"),
        ledger("p4", "-1", lots=(lot,)),
        ledger("p5"),
        ledger("p6"),
    )
    evaluator["fx_ok"] = missing != "fx"
    evaluator["funding_ok"] = missing != "funding"
    result = await check.check_global_kill(Session(), pilot="p7", usd_krw=None)
    assert result.blocked and result.reason == "global_loss_kill"
    assert evaluator["kills"] and evaluator["proofs"][-1] is None


async def test_pending_p4_income_remains_non_latching(evaluator):
    evaluator["ledgers"] = (
        ledger("p2"),
        PilotLedger("p4", None, "USDT", unknown_reasons=("p4_income_refresh_pending",)),
        ledger("p5"),
        ledger("p6"),
    )
    result = await check.check_global_kill(Session(), pilot="p7", usd_krw=None)
    assert result.blocked and result.reason == "p4_income_refresh_pending"
    assert not evaluator["kills"]


async def test_pending_p4_income_does_not_hide_independent_watermark_failure(
    evaluator, monkeypatch
):
    async def unavailable(_session):
        raise RuntimeError("synthetic watermark SELECT failure")

    monkeypatch.setattr(check, "journal_watermark", unavailable)
    evaluator["ledgers"] = (
        ledger("p2"),
        PilotLedger("p4", None, "USDT", unknown_reasons=("p4_income_refresh_pending",)),
        ledger("p5"),
        ledger("p6"),
        ledger("p7"),
    )
    result = await check.check_global_kill(Session(), pilot="p2", usd_krw=None)
    assert result.blocked and result.reason == "global_loss_kill"
    assert "shared_watermark_unreadable" in evaluator["kills"][0][1]["unknown_reasons"]


async def test_unreadable_shared_journal_latches(evaluator):
    evaluator["ledgers"] = (
        PilotLedger("p2", None, "KRW", unknown_reasons=("p2_journal_unreadable",)),
        ledger("p4"),
        ledger("p5"),
        ledger("p6"),
    )
    result = await check.check_global_kill(Session(), pilot="p7", usd_krw=None)
    assert result.blocked and result.reason == "global_loss_kill"
    assert "p2_journal_unreadable" in evaluator["kills"][0][1]["unknown_reasons"]


async def test_p7_event_changes_invalidate_shared_watermark(monkeypatch):
    from unittest.mock import AsyncMock, MagicMock

    from sqlalchemy.ext.asyncio import AsyncConnection

    from app.services.pilot_safety import kill_store

    session = MagicMock(spec=AsyncConnection)
    monkeypatch.setattr(kill_store, "_lock", AsyncMock())
    monkeypatch.setattr(
        kill_store, "read_global_kill_state", AsyncMock(return_value={"killed": False})
    )
    monkeypatch.setattr(
        kill_store, "journal_watermark", AsyncMock(return_value=(1, 2, 3, 4, 6))
    )
    kill_store.set_entry_proof((1, 2, 3, 4, 5))
    assert "review.binance_spot_pilot_events" in kill_store._JOURNALS
    assert await kill_store.entry_blocked_at_fence(session) is True
