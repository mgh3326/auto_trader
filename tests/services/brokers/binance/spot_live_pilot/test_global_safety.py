"""P7 uses the shared four-ledger gate without external evidence requests."""

from decimal import Decimal

import pytest

from app.services.pilot_safety import check
from app.services.pilot_safety.journal_pnl import OpenLot, PilotLedger

pytestmark = pytest.mark.asyncio


class Session:
    # The patched watermark below represents an actual DB session's proof.
    begin_nested = True


def ledger(pilot, amount="0", *, lots=()):
    currency = "USD" if pilot == "p6" else "USDT" if pilot == "p4" else "KRW"
    return PilotLedger(pilot, Decimal(amount), currency, open_lots=lots)


@pytest.fixture
def evaluator(monkeypatch):
    state = {"ledgers": (), "kills": [], "proofs": [], "pilots": None}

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

    async def forbidden(*_args):
        raise AssertionError("P7 must not read a futures funding endpoint")

    monkeypatch.setattr(check, "read_global_kill_state", global_state)
    monkeypatch.setattr(check, "journal_watermark", watermark)
    monkeypatch.setattr(check, "read_ledgers", ledgers)
    monkeypatch.setattr(check, "persist_kill", persist)
    monkeypatch.setattr(check, "p4_funding_covered", forbidden)
    monkeypatch.setattr(check, "set_entry_proof", state["proofs"].append)
    return state


async def test_four_ledger_loss_latches_shared_kill(evaluator):
    evaluator["ledgers"] = (
        ledger("p2", "-1000000"),
        ledger("p4"),
        ledger("p5"),
        ledger("p6"),
    )
    result = await check.check_global_kill(
        Session(), pilot="p7", usd_krw=None, allow_external_evidence=False
    )
    assert result.blocked and result.reason == "global_loss_kill"
    assert evaluator["pilots"] == ("p2", "p4", "p5", "p6")
    assert evaluator["kills"][0][0] == "p7"
    assert evaluator["kills"][0][1]["total_krw"] == "-1000000"


async def test_zero_shared_loss_establishes_watermark(evaluator):
    evaluator["ledgers"] = tuple(ledger(name) for name in ("p2", "p4", "p5", "p6"))
    result = await check.check_global_kill(
        Session(), pilot="p7", usd_krw=None, allow_external_evidence=False
    )
    assert not result.blocked and evaluator["proofs"][-1] == (1, 2, 3, 4)
    assert not evaluator["kills"]


@pytest.mark.parametrize("missing", ["fx", "funding"])
async def test_external_evidence_requirement_refuses_without_false_latch(
    evaluator, missing
):
    lot = OpenLot("p4", "binance_usdm", "BTCUSDT", Decimal("1"), Decimal("100"), "USDT")
    p4 = ledger(
        "p4",
        "-1" if missing == "fx" else "0",
        lots=(lot,) if missing == "funding" else (),
    )
    evaluator["ledgers"] = (ledger("p2"), p4, ledger("p5"), ledger("p6"))
    result = await check.check_global_kill(
        Session(), pilot="p7", usd_krw=None, allow_external_evidence=False
    )
    assert (
        result.blocked and result.reason == "global_safety_external_evidence_required"
    )
    assert not evaluator["kills"]


async def test_pending_p4_income_remains_non_latching(evaluator):
    evaluator["ledgers"] = (
        ledger("p2"),
        PilotLedger("p4", None, "USDT", unknown_reasons=("p4_income_refresh_pending",)),
        ledger("p5"),
        ledger("p6"),
    )
    result = await check.check_global_kill(
        Session(), pilot="p7", usd_krw=None, allow_external_evidence=False
    )
    assert result.blocked and result.reason == "p4_income_refresh_pending"
    assert not evaluator["kills"]


async def test_unreadable_journal_still_latches_when_fx_was_not_read(evaluator):
    evaluator["ledgers"] = (
        PilotLedger("p2", None, "KRW", unknown_reasons=("p2_journal_unreadable",)),
        ledger("p4", "-1"),
        ledger("p5"),
        ledger("p6"),
    )
    result = await check.check_global_kill(
        Session(), pilot="p7", usd_krw=None, allow_external_evidence=False
    )
    assert result.blocked and result.reason == "global_loss_kill"
    assert "p2_journal_unreadable" in evaluator["kills"][0][1]["unknown_reasons"]
