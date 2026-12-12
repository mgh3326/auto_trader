"""Approved Upbit level-plan intents keep their decimal and account bounds."""

import importlib.util
import re
import sqlite3
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.models.execution_intent import (
    INTENT_ACCOUNT_BY_VERSION_SQL,
    INTENT_V3_WITH_UPBIT_SQL,
)
from app.schemas.execution_intent import UpbitLevelPlanIntentV3, contract_digest
from app.services.execution_intent_gateway import (
    level_plan_source,
    live_authority,
    upbit_live_forwarder,
    upbit_store,
)
from app.services.execution_intent_gateway.decisions import ChildSnapshot, ChildState
from app.services.execution_intent_gateway.level_plan_funding import CashUnknown
from app.services.execution_intent_gateway.level_plan_funding_io import (
    UpbitCashReader,
    UpbitPositionReader,
)
from app.services.execution_intent_gateway.level_plan_issuer import (
    LevelPlanRefused,
    _held_upbit,
)
from app.services.execution_intent_gateway.level_plan_source import PriorIntent
from app.services.execution_intent_gateway.plan_binding import (
    snapshot_of_upbit_level_plan,
)
from app.services.execution_intent_gateway.query import SqlLedgerEvidenceReader
from app.services.execution_intent_gateway.store import (
    IntentNotStorable,
    SqlAlchemyGatewayStore,
)
from app.services.strategy_sleeves import intent_orders
from app.services.strategy_sleeves.intent_orders import (
    ChildOrderEvidence,
    IntentChildOrder,
)


def upbit_plan_intent():
    return {
        "schema_version": 3,
        "intent_id": str(uuid4()),
        "strategy": "level_plan.v1",
        "account": "upbit_live",
        "venue": "upbit",
        "execution_mode": "live",
        "symbol": "KRW-BTC",
        "side": "buy",
        "max_quantity_decimal": "0.01000000",
        "max_notional_krw": 1_000_000,
        "limit_price_krw": 100_000_000,
        "max_slippage_bps": 0,
        "expires_at": "2026-12-06T00:00:00Z",
        "inventory": {
            "position_at_authorization": "0.01500000",
            "min_position_after": "0.01500000",
            "max_position_after": "0.02500000",
        },
        "policy_version": "v1",
        "authorization_ref": "level-plan:1",
        "decision_ref": "level-plan:1",
        "level_plan": {
            "scoring_run_id": str(uuid4()),
            "batch_id": 2,
            "plan_id": 3,
            "plan_version": 4,
            "market": "upbit",
            "side": "buy",
            "account_ref": "upbit:upbit:" + "a" * 64,
            "venue": "UPBIT",
            "session": "crypto_24h",
            "invalidation_price_krw": 95_000_000,
        },
    }


def test_upbit_plan_buy_preserves_exact_quantity_and_binding():
    intent = UpbitLevelPlanIntentV3.model_validate(upbit_plan_intent())
    assert intent.max_quantity_decimal == "0.01000000"
    assert intent.level_plan.plan_version == 4
    assert intent.level_plan.market == "upbit"


def test_upbit_reduce_cannot_authorize_more_than_held():
    data = upbit_plan_intent()
    data["side"] = "sell"
    data["level_plan"].update(
        side="reduce", invalidation_price_krw=None, leg="target", delivery="trigger"
    )
    data["inventory"]["min_position_after"] = "0.00500000"
    data["inventory"]["max_position_after"] = "0.01500000"
    UpbitLevelPlanIntentV3.model_validate(data)
    data["max_quantity_decimal"] = "0.02000000"
    with pytest.raises(ValidationError):
        UpbitLevelPlanIntentV3.model_validate(data)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("max_quantity_decimal", "0.010000001"),
        ("max_notional_krw", 5_000_001),
        ("limit_price_krw", 100_000_001),
        ("execution_mode", "shadow"),
    ],
)
def test_upbit_plan_rejects_unrepresentable_or_unsafe_terms(field, value):
    data = upbit_plan_intent()
    data[field] = value
    with pytest.raises(ValidationError):
        UpbitLevelPlanIntentV3.model_validate(data)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("market", "kr"),
        ("venue", "KRX"),
        ("session", "krx_regular"),
        ("account_ref", "acct_" + "a" * 32),
        ("side", "reduce"),
    ],
)
def test_upbit_plan_rejects_mismatched_binding(field, value):
    data = deepcopy(upbit_plan_intent())
    data["level_plan"][field] = value
    with pytest.raises(ValidationError):
        UpbitLevelPlanIntentV3.model_validate(data)


def test_migration_uses_the_same_checks_and_preserves_prior_guard():
    path = (
        Path(__file__).resolve().parents[3]
        / "alembic/versions/20261205_hk8500_upbit_level_intent.py"
    )
    spec = importlib.util.spec_from_file_location("hk8500_migration", path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert INTENT_ACCOUNT_BY_VERSION_SQL == (
        migration.INTENT_ACCOUNT_BY_VERSION_SQL
        + " OR (schema_version = 3 AND account = 'alpaca_paper' AND venue = 'us')"
    )
    assert migration.INTENT_V3_WITH_UPBIT_SQL == INTENT_V3_WITH_UPBIT_SQL
    assert (
        set(migration.UPBIT_NOT_SENT_REASONS)
        == upbit_live_forwarder._PLAN_NOT_SENT_REASONS
    )
    assert (
        "WHERE schema_version = 3 AND account = 'upbit_live'"
        in migration.DOWNGRADE_GUARD
    )
    assert (
        migration._NXT.GUARD_DDL[0].replace(migration._OLD_OTHER, migration._NEW_OTHER)
        == migration.GUARD_DDL[0]
    )


def _upbit_sql_row():
    return {
        "account": "upbit_live",
        "venue": "upbit",
        "schema_version": 3,
        "execution_mode": "live",
        "symbol": "KRW-BTC",
        "side": "buy",
        "decision_ref": "level-plan:1",
        "max_quantity_decimal": 0.01,
        "max_notional_krw": 1_000_000,
        "limit_price_krw": 100_000_000,
        "max_slippage_bps": 0,
        "position_at_authorization_decimal": 0.015,
        "min_position_after_decimal": 0.015,
        "max_position_after_decimal": 0.025,
        "plan_version": 4,
        "plan_account_ref": "upbit:upbit:" + "a" * 64,
        "plan_venue": "UPBIT",
        "plan_session": "crypto_24h",
        "level_plan_id": 3,
        "level_plan_batch_id": 2,
        "scoring_run_id": "a",
        "level_plan_side": "buy",
        "invalidation_price_krw": 95_000_000,
    }


def _check_upbit_sql(row):
    from app.models.execution_intent import UPBIT_LEVEL_PLAN_BRANCH_SQL

    columns = {
        "account",
        "venue",
        "schema_version",
        "execution_mode",
        "mandate_id",
        "sleeve_id",
        "strategy_code_sha",
        "origin",
        "operator_exit_id",
        "decision_ref",
        "symbol",
        "max_quantity",
        "position_at_authorization",
        "min_position_after",
        "max_position_after",
        "max_quantity_decimal",
        "max_notional_krw",
        "limit_price_krw",
        "max_slippage_bps",
        "position_at_authorization_decimal",
        "min_position_after_decimal",
        "max_position_after_decimal",
        "plan_head_id",
        "plan_row_key",
        "plan_action",
        "plan_version",
        "plan_account_ref",
        "plan_venue",
        "plan_session",
        "level_plan_id",
        "level_plan_batch_id",
        "scoring_run_id",
        "level_plan_side",
        "side",
        "level_plan_leg",
        "level_plan_delivery",
        "invalidation_price_krw",
    }
    connection = sqlite3.connect(":memory:")
    connection.create_function("char_length", 1, lambda value: len(value))
    connection.create_function(
        "regexp",
        2,
        lambda pattern, value: (
            value is not None and bool(re.fullmatch(pattern, str(value)))
        ),
    )
    projection = ", ".join(f":{column} AS {column}" for column in sorted(columns))
    expression = UPBIT_LEVEL_PLAN_BRANCH_SQL.replace(" ~ ", " REGEXP ")
    values = {column: row.get(column) for column in columns}
    try:
        return connection.execute(
            f"SELECT ({expression}) FROM (SELECT {projection})", values
        ).fetchone()[0]
    finally:
        connection.close()


def test_upbit_database_shape_rejects_missing_authority_and_binding():
    row = _upbit_sql_row()
    assert _check_upbit_sql(row) == 1
    for field in ("execution_mode", "plan_venue", "plan_session", "plan_account_ref"):
        invalid = {**row, field: None}
        assert _check_upbit_sql(invalid) == 0, field


def test_upbit_database_reduce_needs_a_nonnegative_bound_position():
    row = _upbit_sql_row()
    row.update(
        side="sell",
        level_plan_side="reduce",
        level_plan_leg="target",
        level_plan_delivery="trigger",
        invalidation_price_krw=None,
        max_quantity_decimal=0.015625,
        max_notional_krw=1_562_500,
        position_at_authorization_decimal=0.03125,
        min_position_after_decimal=0.015625,
        max_position_after_decimal=0.03125,
    )
    assert _check_upbit_sql(row) == 1
    row["max_quantity_decimal"] = 0.0625
    assert _check_upbit_sql(row) == 0


def test_upbit_plan_snapshot_keeps_decimal_and_version_binding():
    intent = UpbitLevelPlanIntentV3.model_validate(upbit_plan_intent())
    snapshot = snapshot_of_upbit_level_plan(intent)
    assert str(snapshot.max_quantity_decimal) == "0.01000000"
    assert snapshot.level_plan_id == intent.level_plan.plan_id
    assert snapshot.plan_account_ref == intent.level_plan.account_ref
    assert snapshot.plan_version == 4


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", [None, "false", "TRUE", "1"])
async def test_upbit_plan_storage_gate_refuses_before_database(flag):
    def forbidden_session():
        raise AssertionError("disabled gate reached the database")

    intent = UpbitLevelPlanIntentV3.model_validate(upbit_plan_intent())
    environment = (
        {} if flag is None else {"EXECUTION_INTENT_GATEWAY_UPBIT_LIVE_ENABLED": flag}
    )
    store = SqlAlchemyGatewayStore(forbidden_session, environment=environment)
    with pytest.raises(IntentNotStorable, match="upbit_live_disabled"):
        await store.store_intent(intent, now=intent.expires_at.replace(day=5))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome,reason", [(False, "strategy_not_live"), (None, "strategy_unavailable")]
)
async def test_upbit_plan_storage_refuses_unapproved_or_unreadable_strategy(
    monkeypatch, outcome, reason
):
    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def execute(self, *args, **kwargs):
            raise AssertionError("unapproved strategy reached a write")

    async def strategy(*args, **kwargs):
        if outcome is None:
            raise OSError("registry unavailable")
        return outcome

    monkeypatch.setattr(live_authority, "check_live_strategy", strategy)
    intent = UpbitLevelPlanIntentV3.model_validate(upbit_plan_intent())
    store = SqlAlchemyGatewayStore(
        Session, environment={"EXECUTION_INTENT_GATEWAY_UPBIT_LIVE_ENABLED": "true"}
    )
    with pytest.raises(IntentNotStorable, match=reason):
        await store.store_intent(intent, now=intent.expires_at.replace(day=5))


@pytest.mark.asyncio
async def test_upbit_plan_storage_writes_decimal_shape_after_registry_and_version(
    monkeypatch,
):
    intent = UpbitLevelPlanIntentV3.model_validate(upbit_plan_intent())
    when = intent.expires_at.replace(day=5)
    calls = []

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def execute(self, statement, *args):
            calls.append(statement)

        async def scalar(self, statement):
            if "clock_timestamp" in str(statement):
                return when
            return contract_digest(intent)

        async def commit(self):
            calls.append("commit")

    async def strategy(_reader, *, strategy, market):
        assert (strategy, market) == (intent.strategy, "upbit")
        calls.append("strategy")
        return True

    async def latest(_session, *, market, symbol):
        assert (market, symbol) == ("upbit", intent.symbol)
        calls.append("version")
        return 4

    monkeypatch.setattr(live_authority, "check_live_strategy", strategy)
    monkeypatch.setattr(level_plan_source, "latest_level_plan_version", latest)
    store = SqlAlchemyGatewayStore(
        Session, environment={"EXECUTION_INTENT_GATEWAY_UPBIT_LIVE_ENABLED": "true"}
    )
    await store.store_intent(intent, now=when, quote_observed_at=when)
    insert = next(
        statement for statement in calls if str(statement).startswith("INSERT")
    )
    values = insert.compile().params
    assert str(values["max_quantity_decimal"]) == "0.01000000"
    assert values["max_quantity"] is None
    assert values["plan_account_ref"] == intent.level_plan.account_ref
    assert calls[0] == "strategy" and calls[-1] == "commit"


@pytest.mark.asyncio
async def test_upbit_quote_is_rechecked_after_storage_lock_wait(monkeypatch):
    intent = UpbitLevelPlanIntentV3.model_validate(upbit_plan_intent())
    observed = intent.expires_at.replace(day=5)
    committed = []

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def execute(self, statement, *args):
            return None

        async def scalar(self, statement):
            if "clock_timestamp" in str(statement):
                return observed + timedelta(seconds=6)
            return contract_digest(intent)

        async def commit(self):
            committed.append(True)

    async def live(*args, **kwargs):
        return True

    async def latest(*args, **kwargs):
        return intent.level_plan.plan_version

    monkeypatch.setattr(live_authority, "check_live_strategy", live)
    monkeypatch.setattr(level_plan_source, "latest_level_plan_version", latest)
    store = SqlAlchemyGatewayStore(
        Session, environment={"EXECUTION_INTENT_GATEWAY_UPBIT_LIVE_ENABLED": "true"}
    )
    with pytest.raises(IntentNotStorable, match="quote_stale"):
        await store.store_intent(intent, now=observed, quote_observed_at=observed)
    assert committed == []


@pytest.mark.asyncio
@pytest.mark.parametrize("account", ["upbit_live", "kis_live"])
@pytest.mark.parametrize(
    "delivery,leg", [("trigger", "target"), ("trigger", "stop"), ("pre_submit", "stop")]
)
async def test_live_reduce_quote_expires_while_waiting_to_store(
    monkeypatch, account, delivery, leg
):
    from app.services.execution_intent_gateway.level_plan_issuer import (
        build_reduce_intent,
        check_reduce_row,
    )
    from tests.services.execution_intent_gateway.level_plan_support import (
        DAY,
        NOW,
        fake_close,
    )
    from tests.services.execution_intent_gateway.reduce_support import reduce_row

    if account == "upbit_live":
        data = upbit_plan_intent()
        data["side"] = "sell"
        data["inventory"] = {
            "position_at_authorization": "0.02",
            "min_position_after": "0.01",
            "max_position_after": "0.02",
        }
        data["level_plan"].update(
            side="reduce", invalidation_price_krw=None, delivery=delivery, leg=leg
        )
        intent = UpbitLevelPlanIntentV3.model_validate(data)
        observed = intent.expires_at.replace(day=5)
    else:
        row = reduce_row(account_type="live", mock_only=False, quantity=50)
        intent = build_reduce_intent(
            row=row,
            parsed=check_reduce_row(row, now=NOW, account="kis_live"),
            account_ref="acct_" + "b" * 32,
            position=50,
            sellable=50,
            prior_filled_quantity=0,
            issue_day=DAY,
            session_close=fake_close(DAY)[1],
            delivery=delivery,
            leg=leg,
            account="kis_live",
        )
        observed = NOW
    committed = []

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def execute(self, statement, *args):
            return None

        async def scalar(self, statement):
            if "clock_timestamp" in str(statement):
                return observed + timedelta(seconds=6)
            return contract_digest(intent)

        async def commit(self):
            committed.append(True)

    async def live(*args, **kwargs):
        return True

    async def latest(*args, **kwargs):
        return intent.level_plan.plan_version

    monkeypatch.setattr(live_authority, "check_live_strategy", live)
    monkeypatch.setattr(level_plan_source, "latest_level_plan_version", latest)
    store = SqlAlchemyGatewayStore(
        Session,
        environment={
            "EXECUTION_INTENT_GATEWAY_UPBIT_LIVE_ENABLED": "true",
            "EXECUTION_INTENT_GATEWAY_KIS_LIVE_ENABLED": "true",
        },
    )
    with pytest.raises(IntentNotStorable, match="quote_stale"):
        await store.store_intent(
            intent, now=observed, quote_observed_at=observed, quote_max_age_seconds=5
        )
    assert committed == []


@pytest.mark.asyncio
async def test_upbit_cash_reads_raw_orderable_balance_and_rounds_down():
    async def fetch():
        return [{"currency": "KRW", "balance": "1000000.99", "locked": "3"}]

    assert (await UpbitCashReader(fetch=fetch).read()).orderable_krw == 1_000_000


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rows",
    [
        [],
        [{"currency": "KRW"}],
        [{"currency": "KRW", "balance": "NaN"}],
        [{"currency": "KRW", "balance": True}],
        [{"currency": "KRW", "balance": "1"}, {"currency": "KRW", "balance": "2"}],
    ],
)
async def test_upbit_cash_unknown_never_becomes_zero(rows):
    async def fetch():
        return rows

    with pytest.raises(CashUnknown):
        await UpbitCashReader(fetch=fetch).read()


@pytest.mark.asyncio
async def test_upbit_reduce_uses_broker_orderable_quantity_not_caller_assertions():
    async def fetch():
        return [{"currency": "BTC", "balance": "0.0075", "locked": "0.0025"}]

    position, sellable = await UpbitPositionReader(fetch=fetch)("KRW-BTC", 50, 50)
    assert str(position) == "0.01000000"
    assert str(sellable) == "0.00750000"


@pytest.mark.asyncio
async def test_upbit_reduce_refuses_unreadable_broker_quantity():
    async def fetch():
        return [{"currency": "BTC", "balance": "0.01", "locked": None}]

    with pytest.raises(LevelPlanRefused, match="sellable_unproven"):
        await UpbitPositionReader(fetch=fetch)("KRW-BTC")


@pytest.mark.asyncio
async def test_uncertain_upbit_order_keeps_rounded_up_cash_even_after_expiry():
    now = datetime(2026, 12, 7, tzinfo=UTC)
    intent = UpbitLevelPlanIntentV3.model_validate(upbit_plan_intent())
    snapshot = replace(
        snapshot_of_upbit_level_plan(intent), expires_at=now - timedelta(days=5)
    )
    child = ChildSnapshot(
        child_id=1,
        idempotency_key="lps:uncertain",
        request_digest="digest",
        action="submit",
        target_idempotency_key=None,
        quantity=None,
        quantity_decimal=Decimal("0.00000001"),
        limit_price_krw=100_000_001,
        state=ChildState.UNCERTAIN,
        refusal_reason=None,
        broker_order_id=None,
        result=None,
        created_at=now - timedelta(days=6),
    )

    class Facts:
        async def upbit_settled(self, intent, children):
            return {}

    held = await _held_upbit(
        PriorIntent(snapshot, (child,), None), now=now, superseded=True, facts=Facts()
    )
    assert held.open_krw == 2
    assert held.unsent_krw == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("broker_fill", "ledger_fill", "ledger_side", "settled"),
    [
        ("0", None, "buy", True),
        ("0.005", None, "buy", False),
        ("0.005", "0.005", "buy", True),
        ("0.005", "0.005", "sell", False),
    ],
)
async def test_upbit_settlement_requires_final_broker_and_matching_ledger(
    broker_fill, ledger_fill, ledger_side, settled
):
    intent = snapshot_of_upbit_level_plan(
        UpbitLevelPlanIntentV3.model_validate(upbit_plan_intent())
    )
    child = ChildSnapshot(
        child_id=1,
        idempotency_key="lps:proof-test",
        request_digest="digest",
        action="submit",
        target_idempotency_key=None,
        quantity=None,
        quantity_decimal=Decimal("0.01"),
        limit_price_krw=100_000_000,
        state=ChildState.ACCEPTED,
        refusal_reason=None,
        broker_order_id="uuid-1",
        result=None,
        created_at=datetime(2026, 12, 5, tzinfo=UTC),
    )
    evidence = SimpleNamespace(
        child_id=1,
        order_uuid="uuid-1",
        broker_state="done",
        executed_volume=Decimal(broker_fill),
    )
    ledger = (
        []
        if ledger_fill is None
        else [
            SimpleNamespace(
                broker="upbit",
                account_mode="live",
                currency="KRW",
                broker_order_id="uuid-1",
                instrument_type="crypto",
                symbol="BTC",
                raw_symbol="KRW-BTC",
                side=ledger_side,
                filled_qty=Decimal(ledger_fill),
                filled_at=datetime(2026, 12, 5, tzinfo=UTC),
                source="websocket",
            )
        ]
    )

    class Session:
        async def scalars(self, statement):
            entity = statement.column_descriptions[0]["entity"].__name__
            return {
                "ExecutionChildOrderEvidence": [evidence],
                "ExecutionChildRequest": [],
                "ExecutionLedger": ledger,
            }[entity]

    result = await level_plan_source.upbit_settled_in_session(
        Session(), intent, [child]
    )
    assert (child.idempotency_key in result) is settled


@pytest.mark.asyncio
async def test_upbit_final_aggregate_and_trade_detail_count_once(monkeypatch):
    from app.services.execution_ledger.normalizers import normalize_upbit_order

    intent = snapshot_of_upbit_level_plan(
        UpbitLevelPlanIntentV3.model_validate(upbit_plan_intent())
    )
    child = ChildSnapshot(
        child_id=1,
        idempotency_key="lps:aggregate",
        request_digest="digest",
        action="submit",
        target_idempotency_key=None,
        quantity=None,
        quantity_decimal=Decimal("0.01"),
        limit_price_krw=100_000_000,
        state=ChildState.ACCEPTED,
        refusal_reason=None,
        broker_order_id="uuid-1",
        result=None,
        created_at=datetime(2026, 12, 5, tzinfo=UTC),
    )
    order = {
        "uuid": "uuid-1",
        "state": "done",
        "market": "KRW-BTC",
        "side": "bid",
        "executed_volume": "0.01",
        "price": "100000000",
        "created_at": "2026-12-05T00:00:00+00:00",
    }
    aggregate = normalize_upbit_order({**order, "trades": []})
    detail = normalize_upbit_order(
        {
            **order,
            "trades": [
                {"uuid": "trade-a", "volume": "0.004", "funds": "400000"},
                {"uuid": "trade-b", "volume": "0.006", "funds": "600000"},
            ],
        }
    )
    ledger = [
        SimpleNamespace(
            broker="upbit",
            account_mode="live",
            currency="KRW",
            broker_order_id="uuid-1",
            instrument_type="crypto",
            symbol="BTC",
            raw_symbol="KRW-BTC",
            side="buy",
            filled_qty=Decimal(str(row["quantity"])),
            filled_at=datetime(2026, 12, 5, tzinfo=UTC),
            source="reconciler",
            fill_seq=row["fill_seq"],
            raw_payload_json=row["raw_payload_json"],
        )
        for row in aggregate + detail
    ]
    for index, fill in enumerate(ledger, 1):
        fill.id = index
        fill.filled_price = Decimal("100000000")
        fill.created_at = fill.filled_at
        fill.quarantined_at = None
    evidence = SimpleNamespace(
        child_id=1,
        order_uuid="uuid-1",
        broker_state="done",
        executed_volume=Decimal("0.01"),
    )

    class Session:
        async def scalars(self, statement):
            entity = statement.column_descriptions[0]["entity"].__name__
            return {
                "ExecutionChildOrderEvidence": [evidence],
                "ExecutionChildRequest": [],
                "ExecutionLedger": ledger,
            }[entity]

    result = await level_plan_source.upbit_settled_in_session(
        Session(), intent, [child]
    )
    assert result == {"lps:aggregate": Decimal("0.01")}

    when = child.created_at
    own_order = IntentChildOrder(
        child_id=1,
        intent_id=intent.intent_id,
        idempotency_key=child.idempotency_key,
        symbol=intent.symbol,
        side="buy",
        execution_mode="live",
        decision_ref=None,
        state="accepted",
        quantity=Decimal("0.01"),
        limit_price=Decimal("100000000"),
        broker_order_id="uuid-1",
        intent_created_at=when,
        created_at=when,
        finished_at=when,
        evidence=ChildOrderEvidence(
            order_uuid="uuid-1",
            broker_state="done",
            executed_volume=Decimal("0.01"),
            remaining_volume=Decimal(0),
            observed_at=when,
        ),
    )

    class QuerySession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def execute(self, *args):
            return None

        async def scalars(self, *args):
            return SimpleNamespace(all=lambda: ledger)

        async def rollback(self):
            return None

    async def own_orders(session, intent_id):
        return [own_order]

    monkeypatch.setattr(intent_orders, "load_child_orders_for_intent", own_orders)
    fills = await SqlLedgerEvidenceReader(QuerySession).read_fills(intent, [child])
    assert fills[0]["cumulative_qty"] == "0.01"
    assert len(fills[0]["fills"]) == 2
    original = ledger[1].raw_payload_json
    ledger[1].raw_payload_json = {**original, "state": "cancel"}
    assert (
        await level_plan_source.upbit_settled_in_session(Session(), intent, [child])
        == {}
    )
    with pytest.raises(ValueError, match="missing Upbit trade detail"):
        await SqlLedgerEvidenceReader(QuerySession).read_fills(intent, [child])
    ledger[1].raw_payload_json = original
    ledger[1].filled_price = Decimal("99000000")
    assert (
        await level_plan_source.upbit_settled_in_session(Session(), intent, [child])
        == {}
    )
    with pytest.raises(ValueError, match="Upbit ledger trade mismatch"):
        await SqlLedgerEvidenceReader(QuerySession).read_fills(intent, [child])
    ledger[1].filled_price = Decimal("100000000")
    ledger[1].filled_at += timedelta(seconds=1)
    assert (
        await level_plan_source.upbit_settled_in_session(Session(), intent, [child])
        == {}
    )
    with pytest.raises(ValueError, match="Upbit ledger trade mismatch"):
        await SqlLedgerEvidenceReader(QuerySession).read_fills(intent, [child])
    ledger[1].filled_at -= timedelta(seconds=1)
    # Partial or inconsistent detail cannot silently prove settlement or a fill view.
    ledger.pop()
    assert (
        await level_plan_source.upbit_settled_in_session(Session(), intent, [child])
        == {}
    )
    with pytest.raises(ValueError, match="incomplete Upbit ledger trades"):
        await SqlLedgerEvidenceReader(QuerySession).read_fills(intent, [child])


@pytest.mark.asyncio
async def test_sleeveless_plan_reads_its_own_upbit_orders_and_fills(monkeypatch):
    intent = snapshot_of_upbit_level_plan(
        UpbitLevelPlanIntentV3.model_validate(upbit_plan_intent())
    )
    when = datetime(2026, 12, 5, tzinfo=UTC)
    order = IntentChildOrder(
        child_id=1,
        intent_id=intent.intent_id,
        idempotency_key="lps:fill-test",
        symbol=intent.symbol,
        side="buy",
        execution_mode="live",
        decision_ref="level-plan:1",
        state="accepted",
        quantity=Decimal("0.01"),
        limit_price=Decimal("100000000"),
        broker_order_id="uuid-1",
        intent_created_at=when,
        created_at=when,
        finished_at=when,
    )
    fill = SimpleNamespace(
        id=1,
        broker="upbit",
        account_mode="live",
        currency="KRW",
        broker_order_id="uuid-1",
        instrument_type="crypto",
        symbol="BTC",
        raw_symbol="KRW-BTC",
        side="buy",
        filled_qty=Decimal("0.005"),
        filled_price=Decimal("100000000"),
        filled_at=when,
        created_at=when,
        source="websocket",
        quarantined_at=None,
    )

    class Rows:
        def all(self):
            return [fill]

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def execute(self, *args):
            return None

        async def scalars(self, *args):
            return Rows()

        async def rollback(self):
            return None

    async def load(session, intent_id):
        assert intent_id == intent.intent_id
        return [order]

    monkeypatch.setattr(intent_orders, "load_child_orders_for_intent", load)
    monkeypatch.setattr(upbit_store, "load_child_orders_for_intent", load)
    assert await upbit_store.UpbitGatewayStore(Session).read_intent_orders(intent) == [
        order
    ]
    fills = await SqlLedgerEvidenceReader(Session).read_fills(intent, [])
    assert fills[0]["broker_order_id"] == "uuid-1"
    assert fills[0]["cumulative_qty"] == "0.005"
    listed = upbit_store.intent_json(intent)
    assert listed["level_plan"]["plan_id"] == intent.level_plan_id
