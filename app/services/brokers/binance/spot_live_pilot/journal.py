"""Serialized, append-only P7 claims and evidence."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from . import constants
from .evidence import validate_observation_progress, validate_prior_fills
from .rejections import valid_proof

TABLE = "review.binance_spot_pilot_events"
_REQUEST_ID = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
_FINGERPRINT = re.compile(r"[a-f0-9]{64}\Z")
_KILL_LOCK = "SELECT pg_advisory_xact_lock(hashtextextended('binance-spot-p7-kill', 0))"


class FenceRefused(ValueError):
    """A final transactional safety fence was not satisfied."""


def claim_key(request_id: str, *, cancel: bool = False) -> str:
    if not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id):
        raise ValueError("request_id_invalid")
    prefix = "p7c-" if cancel else "p7-"
    return prefix + hashlib.sha256(request_id.encode("ascii")).hexdigest()[:32]


@dataclass(frozen=True, slots=True)
class OrderClaim:
    request_id: str
    symbol: str
    side: str
    origin: str
    time_in_force: str
    price: Decimal
    quantity: Decimal
    rationale: str | None
    line_ref: str | None
    details: Mapping[str, Any]
    line_price: Decimal | None = None

    @property
    def key(self) -> str:
        return claim_key(self.request_id)


def _json(value: Mapping[str, Any]) -> str:
    return json.dumps(value, allow_nan=False, sort_keys=True, separators=(",", ":"))


def _has_unresolved_dispatch(events: Sequence[Mapping[str, Any]]) -> bool:
    """Separate sender outcomes from proven terminal broker observations."""
    from .projection import ProjectionError, project

    terminal = {"FILLED", "CANCELED", "REJECTED", "EXPIRED", "EXPIRED_IN_MATCH"}
    verify_projection = False
    for dispatch in events:
        kind = dispatch.get("kind")
        if kind not in {"dispatch", "cancel_dispatch"}:
            continue
        key, event_id = dispatch.get("event_key"), dispatch.get("id")
        if not isinstance(key, str) or type(event_id) is not int:
            return True
        outcome_kind = "outcome" if kind == "dispatch" else "cancel_outcome"
        outcomes = [
            row
            for row in events
            if row.get("kind") == outcome_kind and row.get("event_key") == key
        ]
        if (
            len(outcomes) != 1
            or type(outcomes[0].get("id")) is not int
            or outcomes[0]["id"] <= event_id
            or not isinstance(outcomes[0].get("details"), Mapping)
        ):
            return True
        outcome = outcomes[0]["details"]
        status = outcome.get("status")
        if status == "not_sent":
            if outcome.get("proof") != "client_pre_wire":
                return True
            verify_projection = True
            continue
        if status == "rejected":
            if not valid_proof(outcome, "POST" if kind == "dispatch" else "DELETE"):
                return True
            verify_projection = True
            continue
        if status not in {"accepted", "uncertain"}:
            return True
        target = key
        if kind == "cancel_dispatch":
            claims = [
                row
                for row in events
                if row.get("kind") == "cancel_claim" and row.get("event_key") == key
            ]
            if len(claims) != 1 or not isinstance(claims[0].get("details"), Mapping):
                return True
            target = claims[0]["details"].get("order_key")
            if not isinstance(target, str):
                return True
        observations = [
            row
            for row in events
            if row.get("kind") == "observation"
            and row.get("event_key") == target
            and type(row.get("id")) is int
            and row["id"] > event_id
        ]
        if (
            not observations
            or not isinstance(observations[-1].get("details"), Mapping)
            or observations[-1]["details"].get("status") not in terminal
        ):
            return True
        verify_projection = True
    if verify_projection:
        try:
            project(events, now=datetime.now(UTC))
        except (ProjectionError, ValueError, TypeError, KeyError):
            return True
    return False


class Journal:
    """A single dedicated PostgreSQL connection owns the pilot writer lock."""

    def __init__(
        self,
        connection: AsyncConnection,
        fingerprint: str,
        pid: int,
        *,
        writer_lease: bool = True,
    ) -> None:
        if not _FINGERPRINT.fullmatch(fingerprint) or type(pid) is not int:
            raise ValueError("journal_identity_invalid")
        self.connection = connection
        self.fingerprint = fingerprint
        self.pid = pid
        self.writer_lease = writer_lease
        self._fenced_proof: tuple[int, ...] | None = None

    def _require_writer(self) -> None:
        if self.writer_lease is not True:
            raise RuntimeError("journal_writer_lease_required")

    async def check(self) -> None:
        if self.connection.invalidated:
            raise RuntimeError("journal_lease_lost")
        if await self.connection.scalar(text("SELECT pg_backend_pid()")) != self.pid:
            raise RuntimeError("journal_lease_lost")

    async def events(self) -> list[Mapping[str, Any]]:
        await self.check()
        rows = await self.connection.execute(
            text(f"SELECT * FROM {TABLE} WHERE fingerprint = :fp ORDER BY id"),
            {"fp": self.fingerprint},
        )
        return list(rows.mappings().all())

    async def killed(self) -> bool:
        await self.check()
        value = await self.connection.scalar(
            text(
                f"SELECT EXISTS (SELECT 1 FROM {TABLE} WHERE fingerprint = :fp "
                "AND kind IN ('kill_pending','kill'))"
            ),
            {"fp": self.fingerprint},
        )
        if type(value) is not bool:
            raise RuntimeError("pilot_kill_unknown")
        return value

    async def _insert(self, statement: str, params: dict[str, Any]) -> bool:
        await self.check()
        try:
            result = await self.connection.execute(
                text(statement), {**params, "fp": self.fingerprint, "pid": self.pid}
            )
            inserted = result.scalar_one_or_none() is not None
            await self.connection.commit()
            return inserted
        except BaseException:
            await self.connection.rollback()
            raise
        finally:
            # Every insert here commits or rolls back the transaction and
            # therefore releases any transaction-scoped proof fence.
            self._fenced_proof = None

    async def claim_order(self, claim: OrderClaim) -> bool:
        self._require_writer()
        constants.assert_limits_locked()
        disabled_reason = dict(constants.LOCKED_LIMITS.disabled_symbols).get(
            claim.symbol
        )
        if disabled_reason is not None:
            raise FenceRefused(disabled_reason)
        if any(
            value is not None and (not isinstance(value, str) or "\x00" in value)
            for value in (claim.rationale, claim.line_ref)
        ):
            raise ValueError("claim_text_invalid")
        try:
            await self.check()
            # Keep the global-before-local lock order used by entry_fence.
            # This also serializes a direct claim against a concurrent kill.
            await self.connection.execute(text("SELECT pg_advisory_xact_lock(7441001)"))
            await self.connection.execute(text(_KILL_LOCK))
            if await self.killed():
                raise FenceRefused("pilot_killed")
            return await self._claim_order_insert(claim)
        except BaseException:
            self._fenced_proof = None
            await self.connection.rollback()
            raise

    async def _claim_order_insert(self, claim: OrderClaim) -> bool:
        return await self._insert(
            f"INSERT INTO {TABLE} (fingerprint, event_key, kind, request_id, symbol, "
            "side, origin, time_in_force, limit_price, quantity, rationale, line_ref, line_price, details) "
            "SELECT :fp, :key, 'claim', :request_id, :symbol, :side, :origin, :tif, "
            ":price, :quantity, :rationale, :line_ref, :line_price, CAST(:details AS jsonb) "
            "WHERE pg_backend_pid() = :pid ON CONFLICT DO NOTHING RETURNING id",
            {
                "key": claim.key,
                "request_id": claim.request_id,
                "symbol": claim.symbol,
                "side": claim.side,
                "origin": claim.origin,
                "tif": claim.time_in_force,
                "price": claim.price,
                "quantity": claim.quantity,
                "rationale": claim.rationale,
                "line_ref": claim.line_ref,
                "line_price": claim.line_price,
                "details": _json(claim.details),
            },
        )

    async def claim_cancel(
        self, request_id: str, *, order_key: str, symbol: str, order_id: int
    ) -> bool:
        self._require_writer()
        if type(order_id) is not int or order_id < 0:
            raise ValueError("broker_order_id_invalid")
        return await self._insert(
            f"INSERT INTO {TABLE} (fingerprint, event_key, kind, request_id, symbol, details) "
            "SELECT :fp, :key, 'cancel_claim', :request_id, :symbol, CAST(:details AS jsonb) "
            f"WHERE pg_backend_pid() = :pid AND EXISTS (SELECT 1 FROM {TABLE} "
            "WHERE fingerprint = :fp AND event_key = :order_key AND kind = 'claim' "
            "AND symbol = :symbol) ON CONFLICT DO NOTHING RETURNING id",
            {
                "key": claim_key(request_id, cancel=True),
                "request_id": request_id,
                "order_key": order_key,
                "symbol": symbol,
                "details": _json({"order_key": order_key, "order_id": order_id}),
            },
        )

    async def dispatch(
        self,
        key: str,
        *,
        cancel: bool = False,
        details: Mapping[str, Any] | None = None,
    ) -> bool:
        self._require_writer()
        if details is not None and "shared_watermark_after_dispatch" in details:
            from app.services.pilot_safety.kill_store import _JOURNALS

            proof = self._fenced_proof
            if (
                proof is None
                or len(proof) != len(_JOURNALS)
                or _JOURNALS.count(TABLE) != 1
            ):
                raise FenceRefused("global_safety_changed")
            expected = list(proof)
            expected[_JOURNALS.index(TABLE)] += 1
            if details["shared_watermark_after_dispatch"] != expected:
                raise FenceRefused("global_safety_changed")
        claim_kind = "cancel_claim" if cancel else "claim"
        dispatch_kind = "cancel_dispatch" if cancel else "dispatch"
        outcome_kind = "cancel_outcome" if cancel else "outcome"
        return await self._insert(
            f"INSERT INTO {TABLE} (fingerprint, event_key, kind, details) "
            "SELECT :fp, :key, :dispatch_kind, CAST(:details AS jsonb) "
            f"WHERE pg_backend_pid() = :pid AND EXISTS (SELECT 1 FROM {TABLE} "
            "WHERE fingerprint = :fp AND event_key = :key AND kind = :claim_kind) "
            f"AND NOT EXISTS (SELECT 1 FROM {TABLE} WHERE fingerprint = :fp "
            "AND event_key = :key AND kind = :outcome_kind) "
            "ON CONFLICT DO NOTHING RETURNING id",
            {
                "key": key,
                "claim_kind": claim_kind,
                "dispatch_kind": dispatch_kind,
                "outcome_kind": outcome_kind,
                "details": _json(details or {}),
            },
        )

    async def dispatch_buy_with_watermark(self, key: str) -> bool:
        """Commit a BUY marker with the already-verified post-marker proof.

        This is journal-only; the core does not contain a network order sender.
        The surrounding BUY fence must own both short transaction locks.
        """
        from app.services.pilot_safety.kill_store import _JOURNALS

        proof = self._fenced_proof
        if (
            proof is None
            or len(proof) != len(_JOURNALS)
            or any(type(value) is not int or value < 0 for value in proof)
            or _JOURNALS.count(TABLE) != 1
        ):
            raise FenceRefused("global_safety_changed")
        try:
            side = await self.connection.scalar(
                text(
                    f"SELECT side FROM {TABLE} WHERE fingerprint=:fp "
                    "AND event_key=:key AND kind='claim'"
                ),
                {"fp": self.fingerprint, "key": key},
            )
            if side != "BUY":
                raise FenceRefused("buy_claim_required")
            expected = list(proof)
            expected[_JOURNALS.index(TABLE)] += 1
            return await self.dispatch(
                key, details={"shared_watermark_after_dispatch": expected}
            )
        finally:
            # dispatch commits, so the transaction locks are no longer held.
            self._fenced_proof = None

    async def outcome(
        self, key: str, details: Mapping[str, Any], *, cancel: bool = False
    ) -> bool:
        self._require_writer()
        dispatch_kind = "cancel_dispatch" if cancel else "dispatch"
        outcome_kind = "cancel_outcome" if cancel else "outcome"
        return await self._insert(
            f"INSERT INTO {TABLE} (fingerprint, event_key, kind, details) "
            "SELECT :fp, :key, :outcome_kind, CAST(:details AS jsonb) "
            f"WHERE pg_backend_pid() = :pid AND EXISTS (SELECT 1 FROM {TABLE} "
            "WHERE fingerprint = :fp AND event_key = :key AND kind = :dispatch_kind) "
            "ON CONFLICT DO NOTHING RETURNING id",
            {
                "key": key,
                "dispatch_kind": dispatch_kind,
                "outcome_kind": outcome_kind,
                "details": _json(details),
            },
        )

    async def not_sent(self, key: str, *, reason: str, cancel: bool = False) -> bool:
        """Close only a claim that has not acquired its durable send marker."""
        self._require_writer()
        claim_kind = "cancel_claim" if cancel else "claim"
        dispatch_kind = "cancel_dispatch" if cancel else "dispatch"
        outcome_kind = "cancel_outcome" if cancel else "outcome"
        return await self._insert(
            f"INSERT INTO {TABLE} (fingerprint, event_key, kind, details) "
            "SELECT :fp, :key, :outcome_kind, CAST(:details AS jsonb) "
            f"WHERE pg_backend_pid() = :pid AND EXISTS (SELECT 1 FROM {TABLE} "
            "WHERE fingerprint = :fp AND event_key = :key AND kind = :claim_kind) "
            f"AND NOT EXISTS (SELECT 1 FROM {TABLE} WHERE fingerprint = :fp "
            "AND event_key = :key AND kind = :dispatch_kind) "
            "ON CONFLICT DO NOTHING RETURNING id",
            {
                "key": key,
                "claim_kind": claim_kind,
                "dispatch_kind": dispatch_kind,
                "outcome_kind": outcome_kind,
                "details": _json({"status": "not_sent", "reason": reason}),
            },
        )

    async def record_evidence(
        self,
        key: str,
        symbol: str,
        observation: Mapping[str, Any],
        fills: Sequence[Mapping[str, Any]],
    ) -> None:
        """Commit a validated order observation and its distinct fills together."""
        self._require_writer()
        await self.check()
        try:
            for fill in fills:
                trade_id = fill.get("trade_id")
                if not isinstance(trade_id, str) or not re.fullmatch(
                    r"[0-9]{1,64}", trade_id
                ):
                    raise ValueError("trade_id_invalid")
            # P7 evidence writers take this same transaction lock in the
            # trigger. Compare and append under it, without broker I/O.
            await self.connection.execute(text("SELECT pg_advisory_xact_lock(7441001)"))
            previous_result = await self.connection.execute(
                text(
                    f"SELECT kind,symbol,trade_id,details FROM {TABLE} "
                    "WHERE fingerprint=:fp AND event_key=:key "
                    "AND kind IN ('fill','observation') ORDER BY id"
                ),
                {"fp": self.fingerprint, "key": key},
            )
            previous = list(previous_result.mappings().all())
            if any(row.get("symbol") != symbol for row in previous):
                raise ValueError("journal_evidence_invalid")
            validate_prior_fills(
                [row for row in previous if row.get("kind") == "fill"],
                tuple(dict(fill) for fill in fills),
            )
            observations = [row for row in previous if row.get("kind") == "observation"]
            if observations:
                details = observations[-1].get("details")
                if not isinstance(details, Mapping):
                    raise ValueError("journal_evidence_invalid")
                validate_observation_progress(details, observation)
            for fill in fills:
                trade_id = fill.get("trade_id")
                payload = _json(fill)
                inserted = await self.connection.execute(
                    text(
                        f"INSERT INTO {TABLE} (fingerprint,event_key,kind,symbol,trade_id,details) "
                        "SELECT :fp,:key,'fill',:symbol,:trade_id,CAST(:details AS jsonb) "
                        f"WHERE pg_backend_pid() = :pid AND EXISTS (SELECT 1 FROM {TABLE} "
                        "WHERE fingerprint=:fp AND event_key=:key AND kind='claim' AND symbol=:symbol) "
                        "ON CONFLICT DO NOTHING RETURNING id"
                    ),
                    {
                        "fp": self.fingerprint,
                        "key": key,
                        "symbol": symbol,
                        "trade_id": trade_id,
                        "details": payload,
                        "pid": self.pid,
                    },
                )
                if inserted.scalar_one_or_none() is None:
                    existing = await self.connection.execute(
                        text(
                            f"SELECT event_key,details FROM {TABLE} WHERE fingerprint=:fp "
                            "AND symbol=:symbol AND trade_id=:trade_id AND kind='fill'"
                        ),
                        {
                            "fp": self.fingerprint,
                            "symbol": symbol,
                            "trade_id": trade_id,
                        },
                    )
                    row = existing.first()
                    if row is None or row[0] != key:
                        raise RuntimeError("fill_identity_conflict")
                    validate_prior_fills(
                        [{"trade_id": trade_id, "details": row[1]}], (dict(fill),)
                    )
            result = await self.connection.execute(
                text(
                    f"INSERT INTO {TABLE} (fingerprint,event_key,kind,symbol,details) "
                    "SELECT :fp,:key,'observation',:symbol,CAST(:details AS jsonb) "
                    f"WHERE pg_backend_pid()=:pid AND EXISTS (SELECT 1 FROM {TABLE} "
                    "WHERE fingerprint=:fp AND event_key=:key AND kind='claim' AND symbol=:symbol) "
                    "RETURNING id"
                ),
                {
                    "fp": self.fingerprint,
                    "key": key,
                    "symbol": symbol,
                    "details": _json(observation),
                    "pid": self.pid,
                },
            )
            if result.scalar_one_or_none() is None:
                raise RuntimeError("journal_lease_lost_or_claim_missing")
            await self.connection.commit()
        except BaseException:
            await self.connection.rollback()
            raise
        finally:
            # Evidence commit/rollback releases a surrounding entry fence.
            self._fenced_proof = None

    async def kill(self, event_key: str, reason: str) -> str:
        self._fenced_proof = None
        await self.connection.rollback()
        try:
            await self.check()
            await self.connection.execute(text(_KILL_LOCK))
            try:
                # Isolate an unreadable journal from the transaction so the
                # conservative kill latch can still be appended if possible.
                async with self.connection.begin_nested():
                    events = await self.events()
                pending = _has_unresolved_dispatch(events)
            except Exception:  # noqa: BLE001 - unknown evidence means pending
                pending = True
            kind = "kill_pending" if pending else "kill"
            inserted = await self._insert(
                f"INSERT INTO {TABLE} (fingerprint,event_key,kind,details) "
                "SELECT :fp,:key,:kind,CAST(:details AS jsonb) "
                "WHERE pg_backend_pid()=:pid RETURNING id",
                {"key": event_key, "kind": kind, "details": _json({"reason": reason})},
            )
            if not inserted:
                raise RuntimeError("kill_not_recorded")
            return kind
        except BaseException:
            await self.connection.rollback()
            raise

    async def prepare_global_entry(self) -> str | None:
        """Use the standard shared checker and its own evidence services."""
        from app.services.pilot_safety.check import check_global_kill

        await self.check()
        result = await check_global_kill(
            self.connection,
            pilot="p7",
            usd_krw=None,
        )
        if type(result.blocked) is not bool:
            raise RuntimeError("global_safety_unknown")
        return (result.reason or "global_loss_kill") if result.blocked else None

    async def wire_permitted(self, key: str, *, buy: bool) -> bool:
        """Recheck a stored dispatch proof; this method never sends HTTP."""
        from app.services.pilot_safety.kill_store import (
            _JOURNALS,
            journal_watermark,
            read_global_kill_state,
        )

        self._require_writer()
        self._fenced_proof = None
        await self.connection.rollback()
        try:
            await self.check()
            if buy:
                await self.connection.execute(
                    text("SELECT pg_advisory_xact_lock(7441001)")
                )
            await self.connection.execute(text(_KILL_LOCK))
            if await self.killed():
                return False
            result = await self.connection.execute(
                text(
                    f"SELECT d.details,c.side FROM {TABLE} d JOIN {TABLE} c "
                    "ON c.fingerprint=d.fingerprint AND c.event_key=d.event_key "
                    "AND c.kind='claim' WHERE d.fingerprint=:fp "
                    "AND d.event_key=:key AND d.kind='dispatch' "
                    f"AND NOT EXISTS (SELECT 1 FROM {TABLE} o WHERE "
                    "o.fingerprint=d.fingerprint AND o.event_key=d.event_key "
                    "AND o.kind='outcome')"
                ),
                {"fp": self.fingerprint, "key": key},
            )
            row = result.first()
            if row is None or row[1] != ("BUY" if buy else "SELL"):
                return False
            if buy:
                state = await read_global_kill_state(self.connection)
                if type(state.get("killed")) is not bool or state["killed"]:
                    return False
                details = row[0]
                expected = (
                    details.get("shared_watermark_after_dispatch")
                    if isinstance(details, Mapping)
                    else None
                )
                if (
                    not isinstance(expected, list)
                    or len(expected) != len(_JOURNALS)
                    or any(type(value) is not int or value < 0 for value in expected)
                    or tuple(expected) != await journal_watermark(self.connection)
                ):
                    return False
            return True
        finally:
            self._fenced_proof = None
            await self.connection.rollback()

    @asynccontextmanager
    async def entry_fence(self, *, buy: bool) -> AsyncGenerator[None]:
        """Short transaction: global proof, P7 kill, then claim/dispatch commit."""
        from app.services.pilot_safety.kill_store import (
            entry_blocked_at_fence,
            get_entry_proof,
        )

        # Prior checks are reads; start a fresh READ COMMITTED transaction so
        # a kill committed before this fence is visible after acquiring the lock.
        self._require_writer()
        self._fenced_proof = None
        await self.connection.rollback()
        try:
            await self.check()
            if buy:
                proof = get_entry_proof()
                blocked = await entry_blocked_at_fence(self.connection)
                if type(blocked) is not bool or blocked:
                    raise FenceRefused("global_safety_changed")
                self._fenced_proof = proof
            else:
                await self.connection.execute(
                    text("SELECT pg_advisory_xact_lock(7441001)")
                )
            await self.connection.execute(text(_KILL_LOCK))
            if await self.killed():
                raise FenceRefused("pilot_killed")
            yield
            await self.connection.commit()
        except BaseException:
            await self.connection.rollback()
            raise
        finally:
            self._fenced_proof = None


@asynccontextmanager
async def open_journal(
    database_url: str, fingerprint: str, *, lease: bool = True
) -> AsyncGenerator[Journal]:
    if not _FINGERPRINT.fullmatch(fingerprint):
        raise ValueError("journal_identity_invalid")
    # Kill/dispatch fences must see a row committed while they were waiting,
    # even when the PostgreSQL role or database defaults to REPEATABLE READ.
    engine = create_async_engine(
        database_url,
        poolclass=NullPool,
        hide_parameters=True,
        isolation_level="READ COMMITTED",
    )
    try:
        async with engine.connect() as connection:
            if lease:
                acquired = await connection.scalar(
                    text(
                        "SELECT pg_try_advisory_lock(hashtextextended('binance-spot-p7', 0))"
                    )
                )
                if acquired is not True:
                    raise RuntimeError("journal_busy")
            pid = await connection.scalar(text("SELECT pg_backend_pid()"))
            if type(pid) is not int:
                raise RuntimeError("journal_lease_lost")
            await connection.commit()
            yield Journal(connection, fingerprint, pid, writer_lease=lease)
    finally:
        await engine.dispose()
