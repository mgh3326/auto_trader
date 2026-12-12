"""hk 8003 — plan_version advances only when a plan's execution changes (no database)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.services.level_plans import rules, store, v2, versioning
from app.services.level_plans.producer import MarketPlans

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

NOW = datetime(2026, 12, 2, 7, 52, tzinfo=UTC)


def _plan(now: datetime = NOW, symbol: str = "123456") -> rules.Plan:
    bars = tuple(
        rules.Bar(
            time=now - timedelta(days=40 - index),
            open=Decimal("100") + Decimal(index) / 2,
            high=Decimal("100.6") + Decimal(index) / 2,
            low=Decimal("99.4") + Decimal(index) / 2,
            close=Decimal("100") + Decimal(index) / 2,
        )
        for index in range(40)
    )
    return rules.build_plan(
        rules.PlanRequest(
            market="kr",
            symbol=symbol,
            bars=bars,
            cutoff=now,
            observed_at=now,
            expires_at=now + timedelta(days=7),
        )
    )


def _batch(plan: rules.Plan, now: datetime = NOW):
    inputs = {plan.symbol: {"bars": {"count": 40}}}
    return MarketPlans(
        market="kr",
        observed_at=now,
        cutoff_at=now,
        session_date=now.date(),
        rules_version="level-plan-v1",
        params={"top_n": 20},
        watchlist_state="absent",
        warnings=(),
        plans=(plan,),
        inputs=inputs,
    )


class _Result:
    def __init__(self, value=None):
        self.value = value

    def scalar_one(self):
        return self.value

    def mappings(self):
        return self

    def first(self):
        return self.value


class _Db:
    """A symbol's stored rows, in memory; answers the writer's statements."""

    def __init__(self) -> None:
        self.rows: list[dict] = []
        self.batches = 0

    async def execute(self, statement, params=None):
        sql = str(statement)
        if "INSERT INTO public.level_plan_batches" in sql:
            self.batches += 1
            return _Result(self.batches)
        if "pg_advisory_xact_lock" in sql:
            return _Result()
        if "ORDER BY plan_version DESC" in sql:
            return _Result(self.rows[-1] if self.rows else None)
        if "max(plan_version)" in sql:
            return _Result(max((r["plan_version"] for r in self.rows), default=0) + 1)
        if "INSERT INTO public.level_plans" in sql:
            self.rows.append({**params, "plan_version": params["plan_version"]})
            return _Result()
        raise AssertionError(sql)  # pragma: no cover

    def versions(self) -> list[int]:
        return [row["plan_version"] for row in self.rows]


def _stored_as_the_database_returns_it(row: dict) -> dict:
    """The writer's bound values, read back: JSON text becomes a dict again."""
    import json

    out = dict(row)
    for name in ("trigger_params", "price_params"):
        if out.get(name) is not None:
            out[name] = json.loads(out[name])
    return out


class _RoundTripDb(_Db):
    async def execute(self, statement, params=None):
        result = await super().execute(statement, params)
        if "ORDER BY plan_version DESC" in str(statement) and result.value:
            result.value = _stored_as_the_database_returns_it(result.value)
        return result


async def _write(db, plan, now=NOW):
    await store.insert_batch(db, _batch(plan, now))


async def test_the_first_row_of_a_symbol_is_version_one() -> None:
    db = _RoundTripDb()
    await _write(db, _plan())
    assert db.versions() == [1]


async def test_a_batch_with_identical_execution_keeps_the_version() -> None:
    db = _RoundTripDb()
    plan = _plan()
    await _write(db, plan)
    await _write(db, plan)
    # a later batch of the same bars: only explanatory fields move
    later = NOW + timedelta(minutes=30)
    moved = replace(
        plan,
        atr=plan.atr + Decimal("1"),
        data_cutoff=later,
        reason_detail="note",
        budget=plan.budget + 1,
    )
    await _write(db, moved, now=later)
    assert db.versions() == [1, 1, 1]


@pytest.mark.parametrize(
    "change",
    [
        {"buy_limit_price": Decimal("1")},
        {"buy_max_price": Decimal("1000")},
        {"quantity": Decimal("1")},
        {"valid_until": NOW + timedelta(days=30)},
        {"invalidation_price": Decimal("1")},
        {"stop_price": Decimal("1")},
        {"sell_target_price": Decimal("1000")},
    ],
    ids=lambda c: next(iter(c)),
)
async def test_a_change_to_the_execution_advances_the_version(change) -> None:
    db = _RoundTripDb()
    plan = _plan()
    await _write(db, plan)
    await _write(db, replace(plan, **change))
    assert db.versions() == [1, 2]


async def test_a_state_change_advances_the_version() -> None:
    db = _RoundTripDb()
    plan = _plan()
    assert plan.state == "active"
    await _write(db, plan)
    watch = replace(
        plan,
        state="watch",
        reason_code="stale_bars",
        buy_limit_price=None,
        buy_max_price=None,
        quantity=None,
        notional=None,
        sell_target_price=None,
        stop_price=None,
        invalidation_price=None,
        valid_until=None,
    )
    await _write(db, watch)
    assert db.versions() == [1, 2]
    # and a repeated watch keeps its version
    await _write(db, replace(watch, reason_code="price_missing"))
    assert db.versions() == [1, 2, 2]


async def test_the_account_type_and_a_carried_v2_mapping_advance_it() -> None:
    db = _RoundTripDb()
    plan = _plan()
    await _write(db, plan)
    flipped = replace(plan, mock_only=not plan.mock_only)
    await _write(db, flipped)  # account type
    held = v2.derive_reduce_watch(
        market="kr", mock_only=flipped.mock_only, cutoff_at=NOW
    )
    await _write(db, replace(flipped, v2=held))  # a held symbol's side/rule
    assert db.versions() == [1, 2, 3]


async def test_the_same_instant_in_another_offset_is_not_a_change() -> None:
    db = _RoundTripDb()
    plan = _plan()
    await _write(db, plan)
    kst = plan.valid_until.astimezone(timezone_kst())
    await _write(db, replace(plan, valid_until=kst))
    assert db.versions() == [1, 1]


def timezone_kst():
    from zoneinfo import ZoneInfo

    return ZoneInfo("Asia/Seoul")


async def test_a_row_stored_before_v2_is_never_equal_to_a_v2_row() -> None:
    db = _RoundTripDb()
    plan = _plan()
    await _write(db, plan)
    pre_v2 = {
        **db.rows[-1],
        "side": None,
        "trigger_kind": None,
        "trigger_params": None,
        "price_method": None,
    }
    db.rows[-1] = pre_v2
    await _write(db, plan)
    assert db.versions() == [1, 2]


def test_the_execution_key_ignores_decimal_padding_and_json_order() -> None:
    a = {
        "quantity": Decimal("150.000000000000000000"),
        "trigger_params": {"b": "1", "a": "2"},
    }
    b = {"quantity": Decimal("150"), "trigger_params": {"a": "2", "b": "1"}}
    assert versioning.execution_key(a) == versioning.execution_key(b)
    assert versioning.execution_key(
        {"quantity": Decimal("151")}
    ) != versioning.execution_key(b)


def test_the_execution_fields_are_columns_of_the_table() -> None:
    from app.models.level_plan import plans

    assert set(versioning.EXECUTION_FIELDS) <= {c.name for c in plans.columns}
    # what only explains a plan never moves the version
    for explanatory in (
        "reason_code",
        "budget",
        "atr",
        "data_cutoff",
        "input_sha256",
        "notional",
    ):
        assert explanatory not in versioning.EXECUTION_FIELDS


# ---- hk 8024: a held symbol's reduce row keeps its version ------------------


def _held_plan(now: datetime = NOW, *, reserved: Decimal = Decimal(20), **context):
    from datetime import date

    from app.services.level_plans import held
    from tests.services.level_plans.test_held import _peak_bars

    request = rules.PlanRequest(
        market="kr",
        symbol="234567",
        bars=_peak_bars(now),
        cutoff=now,
        observed_at=now,
        expires_at=now + timedelta(days=6),
    )
    result = held.plan_held(
        request,
        held.HeldContext(
            held_quantity=Decimal(120),
            reserved_quantity=reserved,
            session_date=date(2026, 12, 2),
            **context,
        ),
    )
    assert result.plan.state == "active"
    return result.plan


async def test_a_reduce_row_keeps_its_version_while_its_execution_is_unchanged() -> (
    None
):
    db = _RoundTripDb()
    plan = _held_plan()
    await _write(db, plan)
    # a later batch restating the same position: only the explanation moves
    later = NOW + timedelta(minutes=30)
    await _write(
        db,
        replace(plan, data_cutoff=later, atr=plan.atr + 1, reason_detail="note"),
        now=later,
    )
    assert db.versions() == [1, 1]
    stored = db.rows[-1]
    assert stored["side"] == "reduce" and stored["trigger_kind"] == "bid_target_or_stop"
    assert stored["buy_limit_price"] is None and stored["buy_max_price"] is None


async def test_a_change_of_held_quantity_or_reservation_advances_the_version() -> None:
    db = _RoundTripDb()
    await _write(db, _held_plan())
    await _write(db, _held_plan(reserved=Decimal(60)))  # more already on sell orders
    await _write(db, _held_plan(reserved=Decimal(60)))  # unchanged again
    assert db.versions() == [1, 2, 2]


async def test_a_hold_row_keeps_its_version_until_the_thesis_changes() -> None:
    db = _RoundTripDb()

    def hold(thesis: str):
        from datetime import date

        from app.services.level_plans import held
        from tests.services.level_plans.test_held import _peak_bars

        request = rules.PlanRequest(
            market="kr",
            symbol="234567",
            bars=_peak_bars(NOW),
            cutoff=NOW,
            observed_at=NOW,
            expires_at=NOW + timedelta(days=6),
        )
        return held.plan_held(
            request,
            held.HeldContext(
                held_quantity=Decimal(120),
                thesis_state=thesis,
                session_date=date(2026, 12, 2),
            ),
        ).plan

    await _write(db, hold("intact"))
    await _write(db, hold("intact"))
    await _write(db, hold("unreviewed"))  # thesis state and review date change
    assert db.versions() == [1, 1, 2]
    assert db.rows[-1]["judgement"] == "hold"


@pytest.mark.asyncio
async def test_empty_binance_batch_takes_publication_lock_before_insert() -> None:
    class RecordingDb(_Db):
        statements: list[str] = []

        async def execute(self, statement, params=None):
            self.statements.append(str(statement))
            return await super().execute(statement, params)

    db = RecordingDb()
    await store.insert_batch(db, replace(_batch(_plan()), market="binance", plans=()))
    assert len(db.statements) == 2
    assert "pg_advisory_xact_lock(" in db.statements[0]
    assert "INSERT INTO public.level_plan_batches" in db.statements[1]
