"""hk 7651: P4 account resolution for the shared pilot kill.

A pilot process that does not carry the P4 env (P2, P6) resolves the P4
account from the journal itself. Ambiguity or a configured account absent
from the journal stays unknown, so the shared kill still fails closed.
"""

from __future__ import annotations

from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from app.services.brokers.binance.usdm_live_pilot.config import (
    P4_ACCOUNT_FINGERPRINT_ENV,
)
from app.services.pilot_safety import check
from app.services.pilot_safety.journal_pnl import p4_ledger

FP_A = "a" * 64
FP_B = "b" * 64


def _round_trip(fp: str) -> list[tuple[str, str, dict]]:
    """BUY 1 @100 then SELL 1 @110, before INCOME_START: realized 10."""
    return [
        (
            fp,
            "claim:entry",
            {
                "key": "entry",
                "time": "2026-11-29T01:00:00+00:00",
                "symbol": "BTCUSDT",
                "side": "BUY",
            },
        ),
        (fp, "outcome:entry", {"qty": "1", "avg_price": "100"}),
        (
            fp,
            "claim:exit",
            {
                "key": "exit",
                "time": "2026-11-29T02:00:00+00:00",
                "symbol": "BTCUSDT",
                "side": "SELL",
                "exit": True,
            },
        ),
        (fp, "outcome:exit", {"qty": "1", "avg_price": "110"}),
    ]


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return list(self._rows)

    def first(self):
        return self._rows[0] if self._rows else None


class _Journal:
    """Fake session over ``(fingerprint, event_key, details)`` journal rows."""

    def __init__(self, rows):
        self.rows = rows
        self.statements: list[str] = []

    async def execute(self, statement, params=None):
        sql = str(statement)
        self.statements.append(sql)
        if "DISTINCT fingerprint" in sql:
            fps = sorted({fp for fp, _, _ in self.rows})
            return _Result([(fp,) for fp in fps[:2]])
        if "WHERE fingerprint = :account" in sql:
            account = params["account"]
            return _Result(
                [(key, details) for fp, key, details in self.rows if fp == account]
            )
        if "SELECT 1" in sql:
            return _Result([(1,)] if self.rows else [])
        raise AssertionError(f"unexpected statement: {sql}")


@pytest.mark.asyncio
async def test_no_fingerprint_single_account_in_journal_is_computed():
    ledger = await p4_ledger(_Journal(_round_trip(FP_A)))
    assert ledger.unknown_reasons == ()
    assert ledger.realized == Decimal(10)


@pytest.mark.asyncio
async def test_no_fingerprint_two_accounts_in_journal_is_ambiguous():
    session = _Journal(_round_trip(FP_A) + _round_trip(FP_B))
    ledger = await p4_ledger(session)
    assert ledger.realized is None
    assert ledger.unknown_reasons == ("p4_account_ambiguous",)
    assert not any("SELECT event_key" in sql for sql in session.statements)


@pytest.mark.asyncio
async def test_matching_fingerprint_reads_only_that_account():
    ledger = await p4_ledger(_Journal(_round_trip(FP_A)), fingerprint=FP_A)
    assert ledger.realized == Decimal(10)
    assert ledger.unknown_reasons == ()


@pytest.mark.asyncio
async def test_fingerprint_absent_from_journal_is_mismatch():
    ledger = await p4_ledger(_Journal(_round_trip(FP_A)), fingerprint=FP_B)
    assert ledger.realized is None
    assert ledger.unknown_reasons == ("p4_account_mismatch",)


@pytest.mark.asyncio
@pytest.mark.parametrize("fingerprint", [None, FP_A])
async def test_empty_journal_is_zero(fingerprint):
    ledger = await p4_ledger(_Journal([]), fingerprint=fingerprint)
    assert ledger.realized == Decimal(0)
    assert ledger.unknown_reasons == ()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "env, rows, latches, reason",
    [
        (None, _round_trip(FP_A), False, None),
        (None, _round_trip(FP_A) + _round_trip(FP_B), True, "p4_account_ambiguous"),
        (FP_A, _round_trip(FP_A), False, None),
        (FP_B, _round_trip(FP_A), True, "p4_account_mismatch"),
        (None, [], False, None),
    ],
)
async def test_shared_kill_from_a_process_without_p4_env(
    monkeypatch, env, rows, latches, reason
):
    if env is None:
        monkeypatch.delenv(P4_ACCOUNT_FINGERPRINT_ENV, raising=False)
    else:
        monkeypatch.setenv(P4_ACCOUNT_FINGERPRINT_ENV, env)
    monkeypatch.setattr(
        check, "read_global_kill_state", AsyncMock(return_value={"killed": False})
    )
    persist = AsyncMock(return_value=True)
    monkeypatch.setattr(check, "persist_kill", persist)

    result = await check.check_global_kill(
        _Journal(rows), pilot="p2", usd_krw=Decimal(1400), pilots=("p4",)
    )

    assert result.blocked is latches
    assert bool(persist.await_count) is latches
    if latches:
        details = persist.await_args.kwargs["details"]
        assert details["unknown_reasons"] == [reason]


@pytest.mark.asyncio
@pytest.mark.parametrize("rows", [_round_trip(FP_A), []])
@pytest.mark.parametrize(
    "configured",
    ["A" * 64, " ", "\t", f" {FP_A}", f"{FP_A}\n"],
    ids=["upper_hex", "space", "tab", "leading_space", "trailing_newline"],
)
async def test_malformed_env_fingerprint_never_falls_back_to_the_journal(
    monkeypatch, rows, configured
):
    monkeypatch.setenv(P4_ACCOUNT_FINGERPRINT_ENV, configured)
    monkeypatch.setattr(
        check, "read_global_kill_state", AsyncMock(return_value={"killed": False})
    )
    persist = AsyncMock(return_value=True)
    monkeypatch.setattr(check, "persist_kill", persist)
    session = _Journal(rows)

    result = await check.check_global_kill(
        session, pilot="p2", usd_krw=Decimal(1400), pilots=("p4",)
    )

    assert result.blocked
    details = persist.await_args.kwargs["details"]
    assert details["unknown_reasons"] == ["p4_account_fingerprint_invalid"]
    assert session.statements == []


class _SavepointJournal(_Journal):
    """Savepoint-capable fake, as a real AsyncSession is."""

    def begin_nested(self):
        session = self

        class _Savepoint:
            async def __aenter__(self):
                return session

            async def __aexit__(self, *exc):
                return False

        return _Savepoint()


@pytest.mark.asyncio
async def test_malformed_fingerprint_latches_before_the_entry_watermark(monkeypatch):
    monkeypatch.delenv(P4_ACCOUNT_FINGERPRINT_ENV, raising=False)
    monkeypatch.setattr(
        check, "read_global_kill_state", AsyncMock(return_value={"killed": False})
    )
    watermark = AsyncMock(side_effect=RuntimeError("journal unreadable"))
    monkeypatch.setattr(check, "journal_watermark", watermark)
    persist = AsyncMock(return_value=True)
    monkeypatch.setattr(check, "persist_kill", persist)
    session = _SavepointJournal(_round_trip(FP_A))

    result = await check.check_global_kill(
        session,
        pilot="p2",
        usd_krw=Decimal(1400),
        pilots=("p4",),
        p4_fingerprint=f" {FP_A}",
    )

    assert result.blocked
    assert watermark.await_count == 0
    assert session.statements == []
    details = persist.await_args.kwargs["details"]
    assert details["unknown_reasons"] == ["p4_account_fingerprint_invalid"]


@pytest.mark.asyncio
async def test_valid_fingerprint_still_takes_the_entry_watermark(monkeypatch):
    monkeypatch.setattr(
        check, "read_global_kill_state", AsyncMock(return_value={"killed": False})
    )
    watermark = AsyncMock(return_value=(0, 4, 0, 0))
    monkeypatch.setattr(check, "journal_watermark", watermark)
    monkeypatch.setattr(check, "persist_kill", AsyncMock(return_value=True))

    result = await check.check_global_kill(
        _SavepointJournal(_round_trip(FP_A)),
        pilot="p2",
        usd_krw=Decimal(1400),
        pilots=("p4",),
        p4_fingerprint=FP_A,
    )

    assert not result.blocked
    assert watermark.await_count == 1
