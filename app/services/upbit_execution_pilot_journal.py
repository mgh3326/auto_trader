"""Single writer for the append-only Upbit P1 PostgreSQL journal."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import text

# A single enrollment, regardless of which host or credentials run the CLI.
_RUNNER_LOCK = 7372_01
_TRANSITION_LOCK = 7372_02


class PilotBusy(RuntimeError):
    pass


class PilotTransitionRefused(RuntimeError):
    pass


def cancel_allowed(events: list[dict], order_uuid: str, at: datetime) -> bool:
    latest = next(
        (event for event in reversed(events) if event["kind"] == "cancel_entered"), None
    )
    if latest is None:
        return True
    return latest["uuid"] == order_uuid and any(
        event["kind"] == "cancel_result"
        and event["attempt"] == latest["attempt"]
        and event["uuid"] == order_uuid
        and event.get("success") is False
        and event.get("rejection") == "rate_limited"
        and at >= datetime.fromisoformat(event["at"]) + timedelta(seconds=1)
        for event in events
    )


class Journal:
    def __init__(self, sessions=None):
        if sessions is None:
            from app.core.db import AsyncSessionLocal

            sessions = AsyncSessionLocal
        self._sessions = sessions

    @asynccontextmanager
    async def runner_lock(self):
        async with self._sessions() as session, session.begin():
            acquired = await session.scalar(
                text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": _RUNNER_LOCK}
            )
            if not acquired:
                raise PilotBusy
            # Journal writes use separate transactions, so claims commit
            # before the broker call while this coordination lock is retained.
            yield session

    async def append(self, kind: str, *, at: datetime, **fields: Any) -> dict:
        event = {"kind": kind, "at": at.isoformat(), **fields}
        encoded = json.dumps(event, default=str)
        async with self._sessions() as session, session.begin():
            if kind in {
                "kill",
                "send_entered",
                "cancel_entered",
                "cancel_result",
                "terminal",
            }:
                await session.execute(
                    text("SELECT pg_advisory_xact_lock(:key)"),
                    {"key": _TRANSITION_LOCK},
                )
                if kind == "send_entered" and await self._is_killed(session):
                    raise PilotTransitionRefused("pilot_killed")
                if kind != "kill":
                    leg_events = list(
                        await session.scalars(
                            text(
                                "SELECT event FROM public.upbit_execution_pilot_events "
                                "WHERE event->>'key' = :key ORDER BY id"
                            ),
                            {"key": fields["key"]},
                        )
                    )
                    bound = {event["kind"] for event in leg_events}
                    if kind == "cancel_entered" and not cancel_allowed(
                        leg_events, fields["uuid"], at
                    ):
                        raise PilotTransitionRefused("pilot_cancel_already_entered")
                    if (
                        kind == "cancel_result"
                        and fields.get("rejection") == "rate_limited"
                    ):
                        if not any(
                            event["kind"] == "cancel_entered"
                            and event["attempt"] == fields["attempt"]
                            and event["uuid"] == fields["uuid"]
                            for event in leg_events
                        ):
                            raise PilotTransitionRefused(
                                "pilot_cancel_attempt_not_bound"
                            )
                    if "claim" not in bound or "terminal" in bound:
                        raise PilotTransitionRefused("pilot_claim_not_open")
                    if (
                        kind == "terminal"
                        and fields.get("state") == "not_sent"
                        and "send_entered" in bound
                    ):
                        raise PilotTransitionRefused("pilot_send_already_entered")
                    # hk 8442: the one terminal after a committed send marker that
                    # is not broker evidence: the pre-send hook refused after the
                    # marker (plan expired), so the transport never started. It is
                    # only valid right after the marker, with nothing else bound.
                    if (
                        kind == "terminal"
                        and fields.get("state") == "not_sent_after_marker"
                        and (
                            bound != {"claim", "send_entered"}
                            or fields.get("reason") != "plan_expired"
                            or fields.get("quantity") != "0"
                        )
                    ):
                        raise PilotTransitionRefused("pilot_abort_not_after_marker")
            await session.execute(
                text(
                    "INSERT INTO public.upbit_execution_pilot_events (occurred_at, event) "
                    "VALUES (:occurred_at, CAST(:event AS jsonb))"
                ),
                {"occurred_at": at, "event": encoded},
            )
        return json.loads(encoded)

    async def events(self) -> list[dict]:
        async with self._sessions() as session:
            rows = await session.scalars(
                text(
                    "SELECT event FROM public.upbit_execution_pilot_events ORDER BY id"
                )
            )
            return list(rows)

    @staticmethod
    async def _is_killed(session) -> bool:
        return bool(
            await session.scalar(
                text(
                    "SELECT EXISTS (SELECT 1 FROM public.upbit_execution_pilot_events "
                    "WHERE event->>'kind' = 'kill')"
                )
            )
        )

    async def killed(self) -> bool:
        async with self._sessions() as session:
            return await self._is_killed(session)

    async def enroll(self, account: str, *, at: datetime) -> dict:
        async with self.runner_lock():
            if await self.events():
                raise ValueError("pilot_journal_already_initialized")
            return await self.append("enrolled", at=at, account_ref=account)

    async def approved_exit_rungs(self, proposal_id, *, thesis: str) -> list:
        async with self._sessions() as session:
            result = await session.execute(
                text("""
                    SELECT p.symbol, p.order_type, p.approved_at, r.broker_order_id,
                           r.quantity, r.limit_price
                    FROM review.order_proposals p
                    JOIN review.order_proposal_rungs r ON r.proposal_pk = p.id
                    WHERE p.proposal_id = :proposal_id AND p.thesis = :thesis
                      AND p.side = 'sell' AND r.side = 'sell'
                      AND p.market = 'crypto' AND p.account_mode = 'upbit'
                      AND p.approved_at IS NOT NULL
                      AND p.approved_by_channel IN ('telegram', 'web')
                      AND p.approval_nonce_used_at IS NOT NULL
                    ORDER BY r.rung_index
                """),
                {"proposal_id": proposal_id, "thesis": thesis},
            )
            return list(result.mappings())
