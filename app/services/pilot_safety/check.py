"""Global kill check used by every pilot's admission path (hk 7441).

Order matters: a persisted ``global_kill`` blocks first. Otherwise the four
journals are folded into one KRW loss; ``limit_reached`` (which also fires on
unknown — fail closed) persists the kill and emits a ``kill`` alert. Blocking
refuses new entries only; exits and recovery still run.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from app.services.pilot_safety import marks as mark_sources
from app.services.pilot_safety.global_loss import GlobalLoss, combine, limit_reached
from app.services.pilot_safety.journal_pnl import read_ledgers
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
    marks: dict[tuple[str, str], Decimal | None],
    usd_krw: Decimal | None,
    alert: AlertFn | None = None,
    pilots: tuple[str, ...] = ("p2", "p4", "p5", "p6"),
    p4_fingerprint: str | None = None,
    commit_kill: bool = True,
) -> GlobalCheck:
    set_entry_proof(None)
    state = await read_global_kill_state(session)
    if state["killed"]:
        return GlobalCheck(blocked=True, reason="global_loss_kill", gl=None)

    if p4_fingerprint is None:
        configured = os.getenv("BINANCE_USDM_LIVE_PILOT_ACCOUNT_FINGERPRINT", "")
        if re.fullmatch(r"[0-9a-f]{64}", configured):
            p4_fingerprint = configured
    proof = (
        await journal_watermark(session) if hasattr(session, "begin_nested") else None
    )
    ledgers = await read_ledgers(session, pilots=pilots, p4_fingerprint=p4_fingerprint)
    marks = dict(marks)
    lots = [
        lot
        for ledger in ledgers
        for lot in ledger.open_lots
        if (lot.pilot, lot.symbol) not in marks
    ]
    kis = None
    if any(lot.pilot in {"p2", "p6"} for lot in lots):
        from app.services.brokers.kis.client import KISClient

        try:
            kis = KISClient()
        except Exception:  # noqa: BLE001 - missing credentials make marks unknown
            pass
    try:
        for lot in lots:
            key = (lot.pilot, lot.symbol)
            if key in marks:
                continue
            match lot.pilot:
                case "p2":
                    marks[key] = await mark_sources.kis_kr_mark(
                        lot.symbol, kis, session=session
                    )
                case "p4":
                    marks[key] = await mark_sources.binance_usdm_mark(lot.symbol)
                case "p5":
                    marks[key] = await mark_sources.bithumb_mark(lot.symbol)
                case "p6":
                    marks[key] = await mark_sources.kis_us_mark(
                        lot.symbol, lot.venue, kis, session=session
                    )
    finally:
        if kis is not None:
            await kis.close()
    if usd_krw is None and any(
        ledger.currency in {"USD", "USDT"} and (ledger.realized or ledger.open_lots)
        for ledger in ledgers
    ):
        from app.services.exchange_rate_service import get_usd_krw_rate

        try:
            usd_krw = Decimal(str(await get_usd_krw_rate()))
        except Exception:  # noqa: BLE001 - missing FX trips the shared kill
            pass
    for ledger in ledgers:
        if (
            ledger.pilot == "p4"
            and "p4_income_refresh_pending" not in ledger.unknown_reasons
        ):
            for lot in ledger.open_lots:
                if not await mark_sources.p4_funding_covered(
                    lot.symbol, ledger.income_through
                ):
                    marks[(lot.pilot, lot.symbol)] = None
    gl = combine(ledgers, marks, usd_krw)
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
