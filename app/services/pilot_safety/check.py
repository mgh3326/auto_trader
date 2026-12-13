"""Global kill check used by every pilot's admission path (hk 7441).

Order matters: a persisted ``global_kill`` blocks first. Otherwise the pilot
journals are folded into one KRW loss; ``limit_reached`` (which also fires on
unknown — fail closed) persists the kill and emits a ``kill`` alert. Blocking
refuses new entries only; exits and recovery still run.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any

from app.services.brokers.binance.usdm_live_pilot.config import (
    P4_ACCOUNT_FINGERPRINT_ENV,
)
from app.services.brokers.binance.usdm_live_pilot.funding import p4_funding_covered
from app.services.pilot_safety.global_loss import GlobalLoss, combine, limit_reached
from app.services.pilot_safety.journal_pnl import (
    PilotLedger,
    p4_fingerprint_valid,
    read_ledgers,
)
from app.services.pilot_safety.kill_store import (
    journal_watermark,
    persist_kill,
    read_global_kill_state,
    set_entry_proof,
)

AlertFn = Callable[[str, str], bool]


@dataclass(frozen=True, slots=True)
class GlobalCheck:
    blocked: bool
    reason: str | None
    gl: GlobalLoss | None


async def check_global_kill(
    session,
    *,
    pilot: str,
    usd_krw: Decimal | None,
    alert: AlertFn | None = None,
    pilots: tuple[str, ...] = ("p2", "p4", "p5", "p6", "p7"),
    p4_fingerprint: str | None = None,
    commit_kill: bool = True,
) -> GlobalCheck:
    set_entry_proof(None)
    state = await read_global_kill_state(session)
    if state["killed"]:
        return GlobalCheck(blocked=True, reason="global_loss_kill", gl=None)

    if p4_fingerprint is None:
        # Any set value, raw (whitespace included), goes to the P4 reader,
        # which refuses a malformed one; only unset or exactly "" infers.
        configured = os.getenv(P4_ACCOUNT_FINGERPRINT_ENV, "")
        if configured:
            p4_fingerprint = configured
    # A malformed P4 fingerprint can only block: skip the entry watermark
    # (which counts the P4 journal) so it cannot raise before the kill is
    # recorded; the P4 reader turns the value into an unknown that latches.
    p4_invalid = (
        "p4" in pilots
        and p4_fingerprint is not None
        and not p4_fingerprint_valid(p4_fingerprint)
    )
    proof = None
    watermark_unknown = False
    if hasattr(session, "begin_nested") and not p4_invalid:
        try:
            # journal_watermark isolates its SELECT in a savepoint so the
            # existing unknown-evidence kill can still be written.
            proof = await journal_watermark(session)
        except Exception:  # noqa: BLE001 - missing evidence must fail closed
            watermark_unknown = True
    ledgers = await read_ledgers(session, pilots=pilots, p4_fingerprint=p4_fingerprint)
    if watermark_unknown:
        ledgers += (
            PilotLedger(
                pilot="watermark",
                realized=None,
                currency="KRW",
                unknown_reasons=("shared_watermark_unreadable",),
            ),
        )
    if usd_krw is None and any(
        ledger.currency in {"USD", "USDT"} and ledger.realized for ledger in ledgers
    ):
        from app.services.exchange_rate_service import get_usd_krw_rate

        try:
            usd_krw = Decimal(str(await get_usd_krw_rate()))
        except Exception:  # noqa: BLE001 - missing FX trips the shared kill
            pass
    covered_ledgers = []
    for ledger in ledgers:
        if ledger.pilot == "p4" and not ledger.unknown_reasons:
            for lot in ledger.open_lots:
                if not await p4_funding_covered(lot.symbol, ledger.income_through):
                    ledger = replace(
                        ledger,
                        realized=None,
                        unknown_reasons=("p4_funding_coverage_unknown",),
                    )
                    break
        covered_ledgers.append(ledger)
    gl = combine(tuple(covered_ledgers), usd_krw)
    if not limit_reached(gl):
        set_entry_proof(proof)
        return GlobalCheck(blocked=False, reason=None, gl=gl)

    if gl.unknown_reasons == ("p4_income_refresh_pending",):
        return GlobalCheck(blocked=True, reason="p4_income_refresh_pending", gl=gl)

    details: dict[str, Any] = {
        "total_krw": str(gl.total_krw) if gl.total_krw is not None else None,
        "unknown_reasons": list(gl.unknown_reasons),
    }
    wrote = await persist_kill(
        session, pilot=pilot, details=details, commit=commit_kill
    )
    if wrote and alert is not None:
        try:
            alert(
                "kill",
                "global_loss_kill",
                event_key=f"{pilot}:{state}",
                fields=details,
            )
        except Exception:
            pass  # alerts never change the result
    return GlobalCheck(blocked=True, reason="global_loss_kill", gl=gl)
