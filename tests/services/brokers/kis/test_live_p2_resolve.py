import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime, timedelta

import pytest

from app.services.kis_live_p2_dispatch import GATE
from app.services.kis_live_p2_evidence import KST
from app.services.kis_live_p2_journal import PilotJournal
from app.services.kis_live_p2_resolve import (
    ALLOWED_DECISION_REFS,
    ALREADY_RESOLVED,
    ATTESTED_TERMINAL_SOURCE,
    RESOLVED,
    AttestedResolveRefused,
    resolve_claim,
)

NOW = datetime(2026, 11, 30, 9, 40, tzinfo=KST)
CLAIM = "p2-20261130-nxt_pre-000270-buy"
REF = "decision/2026-11-30/at-p2-000270-not-accepted"
BUY = {
    "account_ref": "a" * 64,
    "side": "buy",
    "symbol": "000270",
    "session": "nxt_pre",
    "price": 96_000,
}

pytestmark = pytest.mark.asyncio


class FakeDatabase:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.rows = []

    @asynccontextmanager
    async def session(self):
        yield FakeSession(self)


class FakeSession:
    def __init__(self, server):
        self.server = server
        self.transaction_state = None

    @asynccontextmanager
    async def begin(self):
        self.transaction_state = "began"
        try:
            yield
        finally:
            if self.transaction_state == "locked":
                self.server.lock.release()
            self.transaction_state = None

    async def execute(self, sql, params=None):
        sql = str(sql)
        if sql.startswith("SET TRANSACTION"):
            self.transaction_state = "read_committed"
            return
        if "pg_advisory_xact_lock" in sql:
            await self.server.lock.acquire()
            self.transaction_state = "locked"
            return
        await asyncio.sleep(0)
        if sql.startswith("SELECT"):
            return list(self.server.rows)
        assert sql.startswith("INSERT INTO review.kis_live_p2_nxt_events")
        self.server.rows.append(
            (
                params["signal_id"],
                params["kind"],
                params["at"],
                json.loads(params["payload"]),
            )
        )


@pytest.fixture
def db():
    return FakeDatabase()


@pytest.fixture
def journal(db):
    return PilotJournal(session_factory=db.session)


async def _unresolved_claim(journal):
    await journal.claim(CLAIM, NOW, BUY)
    await journal.append(
        CLAIM, "unresolved", NOW, {"reason": "no_independently_bound_broker_order"}
    )


async def test_allowlisted_claim_resolves_once_and_second_commit_is_a_noop(journal, db):
    await _unresolved_claim(journal)

    result = await journal.resolve_unaccepted_claim(
        CLAIM,
        NOW + timedelta(minutes=5),
        decision_ref=REF,
        actor="operator",
        reason="ok",
    )
    assert result["status"] == RESOLVED
    assert result["zero_fill"] is True

    state = await journal.snapshot(NOW + timedelta(minutes=6))
    assert state.pending == () and state.unresolved == ()
    assert state.events[-1].kind == "rejected"
    assert state.events[-1].payload["decision_ref"] == REF
    assert state.events[-1].payload["terminal_source"] == ATTESTED_TERMINAL_SOURCE
    assert state.events[-1].payload["zero_fill"] is True
    assert state.events[-1].payload["actor"] == "operator"

    rows_before = len(db.rows)
    again = await journal.resolve_unaccepted_claim(
        CLAIM,
        NOW + timedelta(minutes=7),
        decision_ref=REF,
        actor="operator",
        reason="ok",
    )
    assert again["status"] == ALREADY_RESOLVED
    assert len(db.rows) == rows_before


async def test_other_claim_id_is_refused_without_a_write(journal, db):
    await _unresolved_claim(journal)
    before = len(db.rows)
    with pytest.raises(AttestedResolveRefused) as info:
        await journal.resolve_unaccepted_claim(
            "p2-20261130-nxt_pre-005930-buy",
            NOW,
            decision_ref=REF,
            actor="operator",
            reason="ok",
        )
    assert info.value.reason == "claim_not_allowlisted"
    assert len(db.rows) == before


async def test_wrong_decision_ref_is_refused(journal, db):
    await _unresolved_claim(journal)
    before = len(db.rows)
    with pytest.raises(AttestedResolveRefused) as info:
        await journal.resolve_unaccepted_claim(
            CLAIM,
            NOW,
            decision_ref="decision/2026-11-30/at-something-else",
            actor="operator",
            reason="ok",
        )
    assert info.value.reason == "decision_ref_not_allowed"
    assert len(db.rows) == before


async def test_bound_broker_order_is_refused(journal, db):
    await _unresolved_claim(journal)
    await journal.append(
        CLAIM, "ack", NOW, {"order_no": "0000000001", "branch_no": "99999"}
    )
    before = len(db.rows)
    with pytest.raises(AttestedResolveRefused) as info:
        await journal.resolve_unaccepted_claim(
            CLAIM, NOW, decision_ref=REF, actor="operator", reason="ok"
        )
    assert info.value.reason == "claim_has_broker_evidence"
    assert len(db.rows) == before


async def test_filled_or_otherwise_terminal_claim_is_refused(journal, db):
    await _unresolved_claim(journal)
    await journal.append(CLAIM, "rejected", NOW, {"reason": "broker_proved_no_order"})
    before = len(db.rows)
    with pytest.raises(AttestedResolveRefused) as info:
        await journal.resolve_unaccepted_claim(
            CLAIM, NOW, decision_ref=REF, actor="operator", reason="ok"
        )
    assert info.value.reason == "claim_terminal"
    assert len(db.rows) == before


async def test_claim_without_unresolved_event_is_refused(journal):
    await journal.claim(CLAIM, NOW, BUY)
    with pytest.raises(AttestedResolveRefused) as info:
        await journal.resolve_unaccepted_claim(
            CLAIM, NOW, decision_ref=REF, actor="operator", reason="ok"
        )
    assert info.value.reason == "claim_not_unresolved"


async def test_missing_claim_is_refused(journal):
    with pytest.raises(AttestedResolveRefused) as info:
        await journal.resolve_unaccepted_claim(
            CLAIM, NOW, decision_ref=REF, actor="operator", reason="ok"
        )
    assert info.value.reason == "claim_not_found"


async def test_preview_does_not_write_and_commit_needs_the_pilot_gate(
    journal, db, monkeypatch
):
    await _unresolved_claim(journal)
    before = len(db.rows)

    preview = await resolve_claim(
        journal, claim=CLAIM, decision_ref=REF, commit=False, now=NOW
    )
    assert preview["mode"] == "dry_run"
    assert preview["status"] == RESOLVED
    assert len(db.rows) == before

    monkeypatch.delenv(GATE, raising=False)
    with pytest.raises(PermissionError):
        await resolve_claim(
            journal, claim=CLAIM, decision_ref=REF, commit=True, now=NOW
        )
    assert len(db.rows) == before

    monkeypatch.setenv(GATE, "true")
    committed = await resolve_claim(
        journal, claim=CLAIM, decision_ref=REF, commit=True, now=NOW
    )
    assert committed["mode"] == "commit"
    assert committed["status"] == RESOLVED
    assert len(db.rows) == before + 1


async def test_allowlist_is_exactly_one_claim_and_doc_key():
    assert ALLOWED_DECISION_REFS == {CLAIM: REF}


async def test_cli_parses_the_resolve_command():
    from scripts.kis_live_p2_nxt import parse_args

    args = parse_args(["resolve", "--claim", CLAIM, "--decision-ref", REF, "--commit"])
    assert args.command == "resolve"
    assert args.claim == CLAIM
    assert args.decision_ref == REF
    assert args.commit is True
    assert args.actor and args.reason
