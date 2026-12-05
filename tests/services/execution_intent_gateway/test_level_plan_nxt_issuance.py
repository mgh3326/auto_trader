"""hk 8459 — level plan issuance of live ``kr_nxt`` buys as ``kis_live`` NXT intents.

Fake-backed: the real issuer, the real XKRX calendar and the real P2 journal rules
(envelope, quantity, position admission); only the stores and the broker transport
are stand-ins. The SQL of every store runs in CI.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from app.schemas.execution_intent import LiveKisLevelPlanIntentV3
from app.services.execution_intent_gateway import kis_live_forwarder as live
from app.services.execution_intent_gateway import kis_live_nxt, live_authority
from app.services.execution_intent_gateway.level_plan_issuer import (
    NXT_MARKET,
    NXT_SESSIONS,
    NXT_VENUE,
    IssueRequest,
    LevelPlanRefused,
    issue_level_plan_intent,
    krx_session_close,
    level_plan_intent_id,
    nxt_session_end,
    reserved_for_account,
    trigger_child,
)
from app.services.execution_intent_gateway.level_plan_source import SqlLiveFacts
from app.services.execution_intent_gateway.live_authority import (
    KIS_LIVE_ENABLED_ENV,
    KIS_LIVE_NXT_ENABLED_ENV,
)
from app.services.execution_intent_gateway.store import (
    IntentNotStorable,
    SqlAlchemyGatewayStore,
)
from app.services.kis_live_p2_dispatch import GATE as P2_GATE
from app.services.kis_live_p2_journal import (
    _check_position_admission,
    _snapshot,
    check_envelope,
)
from app.services.level_plans import vocabulary
from app.services.nxt_preflight import NxtTradability
from tests.services.execution_intent_gateway import test_live_kis_migration as checks
from tests.services.execution_intent_gateway.level_plan_support import (
    ACCOUNT,
    FakeCash,
    FakeEvidence,
    FakeSource,
    LevelTable,
    MemoryWriter,
    make_funding,
    plan_row,
)
from tests.services.execution_intent_gateway.reduce_support import reduce_row
from tests.services.execution_intent_gateway.support import MemoryGatewayStore
from tests.services.execution_intent_gateway.test_kis_live_forwarder import (
    LiveKillSwitch,
    Registry,
)
from tests.services.execution_intent_gateway.test_kis_live_nxt import (
    FakeJournal,
    FakeP2,
)
from tests.services.execution_intent_gateway.test_level_plan_live_issuance import (
    FakeLive,
)
from tests.services.execution_intent_gateway.test_live_kis_schema import (
    FakeStoreSession,
)

pytestmark = pytest.mark.unit

KST = ZoneInfo("Asia/Seoul")
#: The P2 journal requires a 64-character account reference.
REF = "c" * 64
SYMBOL = "005930"
LIMIT = 70_000
#: p2_order_quantity(70_000) = floor(1,000,000 / 70,000).
PILOT_QUANTITY = 14


def kst(day: str, clock: str) -> datetime:
    return datetime.fromisoformat(f"{day}T{clock}").replace(tzinfo=KST)


def nxt_row(nxt: str = "nxt_pre", **overrides: Any) -> Any:
    values: dict[str, Any] = {
        "market": "kr_nxt",
        "venue": "NXT",
        "session": nxt,
        "account_type": "live",
        "mock_only": False,
        "symbol": SYMBOL,
        "quantity": Decimal("20"),
        "price_lower": Decimal(LIMIT),
        "price_upper": Decimal("70500"),
        "invalidation_price": Decimal("66000"),
        "trigger_params": {"price": str(LIMIT)},
        "valid_until": kst("2027-01-08", "23:59:00"),
    }
    values.update(overrides)
    return plan_row(**values)


BOTH_ON = {KIS_LIVE_NXT_ENABLED_ENV: "true", P2_GATE: "true"}


class Eligibility(FakeLive):
    """FakeLive whose NXT answers are set by the test. The send switches are read by
    the real :class:`SqlLiveFacts` from ``switches``.
    """

    def __init__(
        self,
        *,
        eligible: Any = True,
        unreadable: bool = False,
        switches: dict[str, str] | None = None,
        killed: Any = False,
        journal_down: bool = False,
    ) -> None:
        super().__init__()
        self.eligible = eligible
        self.unreadable = unreadable
        self.switches = dict(BOTH_ON if switches is None else switches)
        self.killed = killed
        self.journal_down = journal_down
        self.eligibility_reads: list[tuple[str, datetime]] = []

    def nxt_send_enabled(self) -> bool:
        return SqlLiveFacts(_ReadOnly, environment=self.switches).nxt_send_enabled()

    async def pilot_killed(self, *, now: datetime) -> bool:
        if self.journal_down:
            raise RuntimeError("journal down")
        return self.killed

    async def nxt_eligible(self, symbol: str, *, now: datetime) -> bool:
        self.eligibility_reads.append((symbol, now))
        if self.unreadable:
            raise RuntimeError("universe down")
        return self.eligible


class World:
    def __init__(self, *rows: Any, facts: Eligibility | None = None) -> None:
        self.table = LevelTable(*(rows or (nxt_row(),)))
        self.store = MemoryGatewayStore(events=[])
        self.source = FakeSource(self.table, self.store)
        self.writer = MemoryWriter(self.store)
        self.facts = facts or Eligibility()
        self.cash_reads: list[FakeCash] = []

    async def issue(
        self,
        now: datetime,
        *,
        plan_id: int = 90001,
        close: Any = krx_session_close,
        account: str = "kis_live",
        **request: Any,
    ) -> Any:
        cash = FakeCash(read_at=now)
        self.cash_reads.append(cash)
        fields: dict[str, Any] = {
            "plan_id": plan_id,
            "position": 0,
            "account_ref": REF if account == "kis_live" else ACCOUNT,
            "account": account,
        }
        fields.update(request)
        return await issue_level_plan_intent(
            self.source,
            FakeEvidence(),
            self.writer,
            request=IssueRequest(**fields),
            now=now,
            funding=make_funding(cash, account=account),
            session_close=close,
            live=self.facts,
        )

    async def refused(self, now: datetime, **kwargs: Any) -> LevelPlanRefused:
        with pytest.raises(LevelPlanRefused) as refused:
            await self.issue(now, **kwargs)
        assert self.writer.stored == []
        return refused.value


def always_open(_day: date) -> tuple[str, datetime | None]:
    return "open", datetime(2000, 1, 1, tzinfo=UTC)


# --- issuance ---------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("nxt", "now", "ends"),
    [
        ("nxt_pre", "07:00:00", "08:50:00"),
        ("nxt_pre", "08:10:00", "08:50:00"),
        ("nxt_after", "10:00:00", "20:00:00"),
        ("nxt_after", "16:00:00", "20:00:00"),
    ],
)
async def test_a_live_kr_nxt_row_issues_an_nxt_intent_to_its_session_end(
    nxt: str, now: str, ends: str
) -> None:
    world = World(nxt_row(nxt))
    result = await world.issue(kst("2026-12-02", now))

    intent = result.intent
    assert isinstance(intent, LiveKisLevelPlanIntentV3)
    assert (intent.account, intent.venue, intent.side) == ("kis_live", "nxt", "buy")
    binding = intent.level_plan
    assert (binding.market, binding.venue, binding.session, binding.side) == (
        "kr_nxt",
        "NXT",
        nxt,
        "buy",
    )
    assert binding.account_ref == REF
    assert intent.intent_id == level_plan_intent_id(
        "kr_nxt", SYMBOL, 3, date(2026, 12, 2)
    )
    assert intent.expires_at == kst("2026-12-02", ends)
    assert intent.max_quantity == PILOT_QUANTITY
    assert intent.max_notional_krw == PILOT_QUANTITY * LIMIT
    assert intent.limit_price_krw == LIMIT
    assert world.facts.strategy_reads == [("level_plan.level-plan-v1", "kr")]
    assert [symbol for symbol, _ in world.facts.eligibility_reads] == [SYMBOL]
    assert (result.snapshot.plan_venue, result.snapshot.plan_session) == (
        "NXT",
        nxt,
    )


@pytest.mark.asyncio
async def test_a_plan_expiring_before_the_session_end_keeps_its_own_expiry() -> None:
    world = World(nxt_row(valid_until=kst("2026-12-02", "08:20:00")))
    result = await world.issue(kst("2026-12-02", "07:00:00"))
    assert result.intent.expires_at == kst("2026-12-02", "08:20:00")


@pytest.mark.asyncio
async def test_a_plan_expiring_before_the_session_opens_is_refused() -> None:
    world = World(nxt_row("nxt_after", valid_until=kst("2026-12-02", "15:40:00")))
    refused = await world.refused(kst("2026-12-02", "10:00:00"))
    assert refused.code == "pilot_envelope_refused"
    assert refused.detail == {"reason": "expires_before_order_window"}


@pytest.mark.asyncio
async def test_the_same_day_again_returns_the_stored_intent() -> None:
    world = World()
    first = await world.issue(kst("2026-12-02", "08:00:00"))
    # Past the new-order cutoff: the stored intent is still the answer.
    second = await world.issue(kst("2026-12-02", "08:40:00"))
    assert (first.created, second.created) == (True, False)
    assert second.intent_id == first.intent_id
    assert len(world.writer.stored) == 1


# --- session, calendar and the P2 envelope ------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("nxt", "now", "code"),
    [
        ("nxt_pre", "08:34:59", None),
        ("nxt_pre", "08:35:00", "pilot_envelope_refused"),
        ("nxt_pre", "08:49:59", "pilot_envelope_refused"),
        ("nxt_pre", "08:50:00", "session_closed"),
        ("nxt_pre", "16:00:00", "session_closed"),
        ("nxt_after", "19:44:59", None),
        ("nxt_after", "19:45:00", "pilot_envelope_refused"),
        ("nxt_after", "19:59:59", "pilot_envelope_refused"),
        ("nxt_after", "20:00:00", "session_closed"),
        ("nxt_after", "23:30:00", "session_closed"),
    ],
)
async def test_issuance_at_the_nxt_session_boundaries(
    nxt: str, now: str, code: str | None
) -> None:
    world = World(nxt_row(nxt))
    if code is None:
        result = await world.issue(kst("2026-12-02", now))
        assert result.created is True
    else:
        assert (await world.refused(kst("2026-12-02", now))).code == code


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "day",
    ["2026-12-05", "2026-12-25"],  # a Saturday and Christmas
)
async def test_a_non_trading_day_is_session_closed(day: str) -> None:
    refused = await World().refused(kst(day, "07:00:00"))
    assert refused.code == "session_closed"


@pytest.mark.asyncio
async def test_an_unknown_calendar_day_is_calendar_unknown() -> None:
    refused = await World().refused(
        kst("2026-12-02", "07:00:00"), close=lambda day: ("unknown", None)
    )
    assert refused.code == "calendar_unknown"


@pytest.mark.asyncio
async def test_the_p2_end_date_bounds_issuance() -> None:
    last = await World().issue(kst("2026-12-31", "07:00:00"), close=always_open)
    assert last.intent.expires_at == kst("2026-12-31", "08:50:00")
    refused = await World().refused(kst("2027-01-04", "07:00:00"), close=always_open)
    assert refused.code == "pilot_envelope_refused"
    assert refused.detail == {"reason": "P2 period has ended"}


@pytest.mark.asyncio
async def test_a_symbol_outside_the_p2_list_is_refused_before_any_read() -> None:
    world = World(nxt_row(symbol="035720"))
    refused = await world.refused(kst("2026-12-02", "07:00:00"))
    assert refused.code == "pilot_envelope_refused"
    assert refused.detail == {"reason": "symbol is outside the fixed P2 list"}
    assert world.facts.eligibility_reads == []
    assert [cash.reads for cash in world.cash_reads] == [0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("facts", "reason"),
    [
        (Eligibility(eligible=False), "nxt_ineligible"),
        # Only a definite True is eligible.
        (Eligibility(eligible=1), "nxt_ineligible"),
        (Eligibility(unreadable=True), "nxt_eligibility_unreadable"),
    ],
)
async def test_a_symbol_that_is_not_proven_nxt_eligible_is_refused(
    facts: Eligibility, reason: str
) -> None:
    world = World(facts=facts)
    refused = await world.refused(kst("2026-12-02", "07:00:00"))
    assert refused.code == "pilot_envelope_refused"
    assert refused.detail == {"reason": reason}
    assert [cash.reads for cash in world.cash_reads] == [0]


# --- nothing is held while no path can send it (PR #3006 review) --------------------

_SWITCHES_OFF = [
    {},
    {KIS_LIVE_NXT_ENABLED_ENV: "true"},
    {P2_GATE: "true"},
    {KIS_LIVE_NXT_ENABLED_ENV: "true", P2_GATE: "TRUE"},
    {KIS_LIVE_NXT_ENABLED_ENV: "1", P2_GATE: "true"},
]


@pytest.mark.asyncio
@pytest.mark.parametrize("switches", _SWITCHES_OFF)
async def test_r4808793393_an_nxt_send_switch_off_stores_and_funds_nothing(
    switches: dict[str, str],
) -> None:
    world = World(facts=Eligibility(switches=switches))
    refused = await world.refused(kst("2026-12-02", "07:00:00"))
    assert refused.code == "kis_live_nxt_disabled"
    assert [cash.reads for cash in world.cash_reads] == [0]
    assert world.facts.eligibility_reads == []


@pytest.mark.asyncio
@pytest.mark.parametrize("switches", _SWITCHES_OFF)
async def test_r4808800129_the_store_holds_no_nxt_intent_without_both_switches(
    switches: dict[str, str],
) -> None:
    built = (await World().issue(kst("2026-12-02", "07:00:00"))).intent

    def no_database() -> Any:
        raise AssertionError("a disabled NXT switch reached the database")

    store = SqlAlchemyGatewayStore(
        no_database, environment={KIS_LIVE_ENABLED_ENV: "true", **switches}
    )
    with pytest.raises(IntentNotStorable, match="kis_live_nxt_disabled"):
        await store.store_intent(built, now=kst("2026-12-02", "07:00:00"))
    # The issuer says the store's refusal as its own closed answer.
    world = World()
    world.writer.store_intent = store.store_intent  # type: ignore[method-assign]
    assert (await world.refused(kst("2026-12-02", "07:00:00"))).code == (
        "kis_live_nxt_disabled"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("switch", [KIS_LIVE_NXT_ENABLED_ENV, P2_GATE])
async def test_r4808800129_a_switch_turned_off_during_the_insert_commits_nothing(
    switch: str,
) -> None:
    built = (await World().issue(kst("2026-12-02", "07:00:00"))).intent
    environment = {KIS_LIVE_ENABLED_ENV: "true", **BOTH_ON}

    class TurnsOff(FakeStoreSession):
        async def execute(self, statement: Any, params: Any = None) -> Any:
            if str(statement).startswith("INSERT INTO review.execution_intents"):
                environment[switch] = "false"
            return await super().execute(statement, params)

    db = TurnsOff(built, "live")
    store = SqlAlchemyGatewayStore(lambda: db, environment=environment)  # type: ignore[arg-type,return-value]
    with pytest.raises(IntentNotStorable, match="kis_live_nxt_disabled"):
        await store.store_intent(built, now=kst("2026-12-02", "07:00:00"))
    assert db.inserted and not db.committed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("facts", "code", "detail"),
    [
        (Eligibility(killed=True), "pilot_killed", {}),
        (
            Eligibility(journal_down=True),
            "pilot_envelope_refused",
            {"reason": "pilot_journal_unreadable"},
        ),
    ],
)
async def test_r4808800129_a_killed_or_unreadable_p2_journal_issues_nothing(
    facts: Eligibility, code: str, detail: dict[str, str]
) -> None:
    world = World(facts=facts)
    refused = await world.refused(kst("2026-12-02", "07:00:00"))
    assert (refused.code, dict(refused.detail)) == (code, detail)
    assert [cash.reads for cash in world.cash_reads] == [0]


class _JournalDb:
    def __init__(self, rows: list[tuple[str, str, datetime, dict]]) -> None:
        self.rows = rows

    async def __aenter__(self) -> _JournalDb:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    def begin(self) -> _JournalDb:
        return self

    async def execute(self, statement: Any, params: Any = None) -> list[Any]:
        sql = str(statement)
        if "FROM review.kis_live_p2_nxt_events" in sql:
            return list(self.rows)
        assert sql.startswith(("SET TRANSACTION", "SELECT pg_advisory_xact_lock"))
        return []


@pytest.mark.asyncio
@pytest.mark.parametrize("killed", [True, False])
async def test_the_kill_read_is_the_p2_journals_own(killed: bool) -> None:
    now = kst("2026-12-02", "07:00:00")
    rows = [("", "kill", now, {})] if killed else []
    facts = SqlLiveFacts(lambda: _JournalDb(rows))  # type: ignore[arg-type,return-value]
    assert await facts.pilot_killed(now=now) is killed


def test_the_p2_switch_name_is_one_name() -> None:
    assert live_authority.P2_NXT_ENABLED_ENV == P2_GATE == kis_live_nxt.P2_GATE


# --- the P2 quantity rule -----------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("limit", "planned", "quantity"),
    [
        (70_000, 100, 14),
        (70_000, 14, 14),
        (1_000_000, 3, 1),
        (1_200_000, 1, 1),
        (1_500_000, 3, 1),
    ],
)
async def test_the_quantity_is_the_p2_order_quantity(
    limit: int, planned: int, quantity: int
) -> None:
    row = nxt_row(
        price_lower=Decimal(limit),
        price_upper=Decimal(limit),
        invalidation_price=Decimal(limit - 1_000),
        quantity=Decimal(planned),
    )
    result = await World(row).issue(kst("2026-12-02", "07:00:00"))
    assert result.intent.max_quantity == quantity
    assert result.intent.max_notional_krw == quantity * limit


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("limit", "planned"),
    [
        (70_000, 13),  # less of the plan than one P2 order
        (1_501_000, 3),  # above the P2 price cap
    ],
)
async def test_a_plan_that_cannot_make_one_p2_order_is_refused(
    limit: int, planned: int
) -> None:
    row = nxt_row(
        price_lower=Decimal(limit),
        price_upper=Decimal(limit),
        invalidation_price=Decimal(limit - 1_000),
        quantity=Decimal(planned),
    )
    refused = await World(row).refused(kst("2026-12-02", "07:00:00"))
    assert refused.code == "pilot_order_terms_refused"


# --- what stays refused -------------------------------------------------------------


@pytest.mark.asyncio
async def test_kis_mock_still_refuses_kr_nxt_rows() -> None:
    mock = World(nxt_row(account_type="mock", mock_only=True))
    refused = await mock.refused(kst("2026-12-02", "07:00:00"), account="kis_mock")
    assert refused.code == "market_not_supported"
    refused = await World().refused(kst("2026-12-02", "07:00:00"), account="kis_mock")
    assert refused.code == "account_type_not_mock"


@pytest.mark.asyncio
async def test_a_kr_nxt_reduce_row_is_still_refused() -> None:
    row = reduce_row(
        market="kr_nxt",
        venue="NXT",
        session="nxt_pre",
        account_type="live",
        mock_only=False,
        symbol=SYMBOL,
    )
    refused = await World(row).refused(
        kst("2026-12-02", "07:00:00"),
        plan_id=row.plan_id,
        position=120,
        sellable=100,
        delivery="pre_submit",
        leg="target",
    )
    assert refused.code == "market_not_supported"


@pytest.mark.asyncio
async def test_a_strategy_not_live_for_kr_is_refused() -> None:
    facts = Eligibility()
    facts.live = False
    refused = await World(facts=facts).refused(kst("2026-12-02", "07:00:00"))
    assert refused.code == "strategy_not_live"
    assert facts.eligibility_reads == []


# --- earlier NXT intents ------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("filled", "expected"),
    [(None, "prior_intent_unsettled"), (5, 14), (10, "pilot_order_terms_refused")],
)
async def test_an_earlier_nxt_order_is_settled_by_rule_a_only(
    filled: int | None, expected: int | str
) -> None:
    from app.services.execution_intent_gateway.decisions import (
        ChildSnapshot,
        ChildState,
    )

    world = World()
    prior = await world.issue(kst("2026-12-02", "08:00:00"))
    child = ChildSnapshot(
        child_id=1,
        idempotency_key="lps:nxt-prior",
        request_digest="d",
        action="submit",
        target_idempotency_key=None,
        quantity=prior.intent.max_quantity,
        limit_price_krw=LIMIT,
        state=ChildState.ACCEPTED,
        refusal_reason=None,
        broker_order_id="777",
        result=None,
        created_at=kst("2026-12-02", "08:00:00"),
    )
    world.store.children.append(child)
    world.store._intent_of_child[child.child_id] = prior.intent_id
    newer = world.table.add(**_nxt_fields(nxt="nxt_after"))
    if filled is not None:
        world.facts.settled_roots["lps:nxt-prior"] = filled
    world.writer.stored.clear()

    if isinstance(expected, str):
        refused = await world.refused(
            kst("2026-12-02", "16:00:00"), plan_id=newer.plan_id
        )
        assert refused.code == expected
    else:
        result = await world.issue(kst("2026-12-02", "16:00:00"), plan_id=newer.plan_id)
        assert result.prior_filled_quantity == filled
        assert result.intent.max_quantity == expected


def _nxt_fields(**overrides: Any) -> dict[str, Any]:
    row = nxt_row(**overrides)
    fields = {name: getattr(row, name) for name in row.__dataclass_fields__}
    del fields["plan_id"], fields["plan_version"]
    return fields


@pytest.mark.asyncio
async def test_a_superseded_nxt_intent_releases_its_unsent_hold() -> None:
    world = World()
    now = kst("2026-12-02", "08:00:00")
    await world.issue(now)

    async def reserved() -> int:
        book = await reserved_for_account(
            world.source,
            FakeEvidence(),
            now=now,
            account="kis_live",
            live=world.facts,
        )
        return book.total_krw

    assert await reserved() == PILOT_QUANTITY * LIMIT
    world.table.add(**_nxt_fields(nxt="nxt_after"))
    assert await reserved() == 0


# --- the intent can be claimed ------------------------------------------------------


class AdmittingJournal(FakeJournal):
    """The P2 journal's own claim rules over an empty journal."""

    async def claim(self, signal_id: str, now: datetime, payload: dict) -> None:
        check_envelope(now, payload)
        _check_position_admission(_snapshot(now, ()), payload)
        await super().claim(signal_id, now, payload)


@pytest.mark.asyncio
async def test_the_issued_intent_is_claimed_and_sent_by_the_e1_forwarder(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(P2_GATE, "true")
    monkeypatch.setattr(live, "_wire_account_ref", lambda: (REF, "NXT"))
    world = World(nxt_row(rule_version="v1"))
    result = await world.issue(kst("2026-12-02", "07:00:00"))
    registry = Registry()
    registry.plan_version = 3
    journal = AdmittingJournal()
    p2 = FakeP2()
    send = kst("2026-12-02", "08:10:00")
    owner = live.KisLiveForwarder(
        session_factory=registry.session,
        kill_switch=LiveKillSwitch(),
        journal=None,
        environment={KIS_LIVE_ENABLED_ENV: "true", KIS_LIVE_NXT_ENABLED_ENV: "true"},
        clock=lambda: send,
        account_ref=lambda: REF,
        p2_journal=lambda: journal,
        p2_submit=p2,
    )

    sent = await owner.submit(result.snapshot, trigger_child(result.snapshot))

    assert sent.accepted, sent.not_sent_reason
    ((_, payload),) = journal.claims
    assert (payload["session"], payload["venue"], payload["origin"]) == (
        "nxt_pre",
        "NXT",
        "e1",
    )
    assert payload["quantity"] == PILOT_QUANTITY
    assert p2.wire == 1


# --- the stored shape and the shared readers ----------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("nxt", sorted(NXT_SESSIONS))
async def test_the_issued_intent_passes_the_stored_v3_check(nxt: str) -> None:
    result = await World(nxt_row(nxt)).issue(kst("2026-12-02", "07:00:00"))
    snapshot = result.snapshot
    row = checks.live_row(
        venue=snapshot.venue,
        max_quantity=snapshot.max_quantity,
        max_notional_krw=snapshot.max_notional_krw,
        limit_price_krw=snapshot.limit_price_krw,
        max_slippage_bps=snapshot.max_slippage_bps,
        position_at_authorization=snapshot.position_at_authorization,
        min_position_after=snapshot.min_position_after,
        max_position_after=snapshot.max_position_after,
        plan_version=snapshot.plan_version,
        plan_account_ref=snapshot.plan_account_ref,
        plan_venue=snapshot.plan_venue,
        plan_session=snapshot.plan_session,
        invalidation_price_krw=snapshot.invalidation_price_krw,
        level_plan_id=snapshot.level_plan_id,
        level_plan_batch_id=snapshot.level_plan_batch_id,
        scoring_run_id=str(snapshot.scoring_run_id),
    )
    assert checks.accepts(row)


def test_the_nxt_sessions_are_the_vocabularys_and_the_forwarders() -> None:
    assert NXT_SESSIONS == set(kis_live_nxt.NXT_SESSIONS)
    assert NXT_SESSIONS == {
        name
        for market, venue, name in vocabulary.MARKET_VENUE_SESSIONS
        if (market, venue) == (NXT_MARKET, NXT_VENUE)
    }
    day = date(2026, 12, 2)
    assert nxt_session_end("nxt_pre", day) == kst("2026-12-02", "08:50:00")
    assert nxt_session_end("nxt_after", day) == kst("2026-12-02", "20:00:00")


class _ReadOnly:
    async def __aenter__(self) -> _ReadOnly:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    async def execute(self, statement: Any) -> None:
        assert str(statement) == "SET TRANSACTION READ ONLY"

    async def rollback(self) -> None:
        return None


_FRESH = datetime(2026, 12, 1, 12, 0, tzinfo=KST)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("evidence", "expected"),
    [
        (NxtTradability(True, False, _FRESH), True),
        (NxtTradability(True, None, _FRESH), True),
        (NxtTradability(True, True, _FRESH), False),
        (NxtTradability(False, False, _FRESH), False),
        (NxtTradability(True, False, datetime(2026, 11, 29, tzinfo=KST)), False),
        (NxtTradability(True, False, None), False),
        (None, False),
    ],
)
async def test_the_eligibility_read_answers_as_the_p2_runner_does(
    monkeypatch: pytest.MonkeyPatch,
    evidence: NxtTradability | None,
    expected: bool,
) -> None:
    from app.services import kis_live_p2_adapter, kr_symbol_universe_service

    async def tradability(symbols: list[str], db: Any = None) -> dict[str, Any]:
        assert symbols == [SYMBOL]
        return {} if evidence is None else {SYMBOL: evidence}

    monkeypatch.setattr(
        kr_symbol_universe_service, "get_kr_nxt_tradability", tradability
    )
    now = kst("2026-12-02", "08:00:00")
    assert await SqlLiveFacts(_ReadOnly).nxt_eligible(SYMBOL, now=now) is expected
    assert await kis_live_p2_adapter.nxt_eligible(SYMBOL, now) is expected
