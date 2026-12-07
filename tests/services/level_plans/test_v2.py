"""hk 8002 — the v1 -> v2 mapping and the v2 read shape (no database)."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import pytest

from app.schemas.level_plans import LevelPlansResponse
from app.schemas.level_plans_v2 import LevelPlansResponseV2
from app.services.level_plans import service, v2, vocabulary
from tests.services.level_plans import _fake_db as fake

pytestmark = [pytest.mark.unit]

GOLDEN = (
    Path(__file__).resolve().parents[2]
    / "fixtures"
    / "level_plans"
    / "v1_read_golden.json"
)
LIMIT = Decimal("10000")
MAX = Decimal("10200")


def _derive(market: str, *, state="active", mock_only=True, cutoff=fake.CUTOFF):
    return v2.derive(
        market=market,
        state=state,
        buy_limit_price=LIMIT if state == "active" else None,
        buy_max_price=MAX if state == "active" else None,
        mock_only=mock_only,
        cutoff_at=cutoff,
        rules_version="level-plan-v1",
    )


@pytest.mark.parametrize("market", vocabulary.MARKETS)
def test_every_market_maps_to_an_allowed_market_venue_session(market: str) -> None:
    fields = _derive(market)
    assert (market, fields.venue, fields.session) in vocabulary.MARKET_VENUE_SESSIONS
    assert fields.side == "buy"
    assert fields.horizon == "short"
    assert fields.rule_version == "level-plan-v1"
    assert (fields.judgement, fields.thesis_state, fields.next_review_date) == (
        None,
        None,
        None,
    )


def test_an_active_plan_stores_trigger_and_order_price_apart() -> None:
    fields = _derive("kr")
    assert fields.trigger_kind == "price_at_or_below"
    assert fields.trigger_params == {"price": "10000"}
    assert fields.price_method == "limit_zone"
    assert (fields.price_lower, fields.price_upper) == (LIMIT, MAX)


def test_a_watch_plan_has_no_trigger_and_no_order_price() -> None:
    fields = _derive("kr", state="watch")
    assert fields.trigger_kind is None
    assert fields.trigger_params is None
    assert fields.price_method is None
    assert fields.price_lower is None
    assert fields.price_upper is None


@pytest.mark.parametrize(
    ("hour", "minute", "expected"),
    [
        (7, 52, "nxt_pre"),
        (8, 49, "nxt_pre"),
        (8, 50, "nxt_after"),
        (15, 47, "nxt_after"),
    ],
)
def test_the_nxt_session_follows_the_kst_cutoff(hour, minute, expected) -> None:
    # 2026-12-02 is a UTC date; build the cutoff from its KST wall time.
    cutoff = datetime(2026, 12, 2, hour, minute, tzinfo=v2._KST).astimezone(UTC)
    assert _derive("kr_nxt", cutoff=cutoff).session == expected


@pytest.mark.parametrize(
    ("market", "mock_only", "account_type"),
    [
        ("kr", False, "live"),
        ("kr", True, "mock"),
        ("upbit", True, "mock"),
        ("binance", True, "demo"),
        ("us", True, "mock"),
    ],
)
def test_account_type_follows_mock_only(market, mock_only, account_type) -> None:
    assert _derive(market, mock_only=mock_only).account_type == account_type


def test_plain_is_exact_without_exponent_or_padding() -> None:
    assert v2.plain(Decimal("118000.000000000000")) == "118000"
    assert v2.plain(Decimal("1E+5")) == "100000"
    assert v2.plain(Decimal("0.010000")) == "0.01"
    assert v2.plain(Decimal("0E-12")) == "0"
    assert v2.plain(None) is None


def test_the_v2_vocabularies_are_closed_and_distinct() -> None:
    for words in (
        vocabulary.PLAN_SESSIONS,
        vocabulary.PLAN_VENUES,
        vocabulary.ACCOUNT_TYPES,
        vocabulary.PLAN_SIDES,
        vocabulary.HORIZONS,
        vocabulary.JUDGEMENTS,
        vocabulary.THESIS_STATES,
        vocabulary.TRIGGER_KINDS,
        vocabulary.PRICE_METHODS,
    ):
        assert len(set(words)) == len(words)
    assert set(vocabulary.MARKET_VENUE_SESSIONS) == {
        (m, v, s) for m, v, s in vocabulary.MARKET_VENUE_SESSIONS
    }
    for market, venue, session in vocabulary.MARKET_VENUE_SESSIONS:
        assert market in vocabulary.MARKETS
        assert venue in vocabulary.PLAN_VENUES
        assert session in vocabulary.PLAN_SESSIONS


def test_the_scoring_run_is_stored_as_a_canonical_uuid() -> None:
    from app.services.level_plans import store

    upper = "AAAAAAAA-AAAA-4AAA-8AAA-AAAAAAAAAAAA"
    assert store._scoring_run_id({"scoring_run_id": upper}) == upper.lower()
    assert store._scoring_run_id({}) is None
    with pytest.raises(ValueError):
        store._scoring_run_id({"scoring_run_id": "not-a-uuid"})


# --- read shape -------------------------------------------------------------


def _stored(**overrides):
    base = {
        **fake.V2_NULLS,
        "scoring_run_id": fake.RUN_ID,
        "session": "krx_regular",
        "venue": "KRX",
        "account_type": "mock",
        "side": "buy",
        "rule_version": "level-plan-v1",
        "horizon": "short",
        "trigger_kind": "price_at_or_below",
        "trigger_params": {"price": "10000"},
        "price_method": "limit_zone",
        "price_lower": Decimal("10000.000000000000"),
        "price_upper": Decimal("10200.000000000000"),
    }
    base.update(overrides)
    return fake.row(**base)


@pytest.mark.asyncio
async def test_a_stored_v2_row_is_served_as_stored() -> None:
    payload = await service.read_current_v2(fake.FakeDb([_stored()]), "kr")
    LevelPlansResponseV2(**payload)  # the response model accepts it
    (plan,) = payload["plans"]
    assert plan["v2_source"] == "stored"
    assert plan["plan_id"] == 90001
    assert plan["batch_id"] == 4101
    assert plan["plan_version"] == 3
    assert plan["scoring_run_id"] == fake.RUN_ID
    assert plan["trigger"] == {
        "kind": "price_at_or_below",
        "params": {"price": "10000"},
    }
    assert plan["order_price"] == {
        "method": "limit_zone",
        "lower_bound": "10000",
        "upper_bound": "10200",
        "params": None,
    }
    assert plan["quantity"] == "150"
    assert plan["expiry"] == "2026-12-08T14:59:00+00:00"
    assert plan["long_horizon"] is None
    assert payload["batch_id"] == 4101
    assert payload["scoring_run_id"] == fake.RUN_ID


@pytest.mark.asyncio
async def test_a_pre_v2_row_is_derived_with_the_same_mapping() -> None:
    legacy = fake.row(**fake.V2_NULLS, **{})
    payload = await service.read_current_v2(fake.FakeDb([legacy]), "kr")
    (plan,) = payload["plans"]
    assert plan["v2_source"] == "derived"
    assert plan["side"] == "buy"
    assert plan["session"] == "krx_regular"
    assert plan["venue"] == "KRX"
    assert plan["account_type"] == "mock"
    assert plan["trigger"]["params"] == {"price": "10000"}
    assert plan["order_price"]["upper_bound"] == "10200"
    # The scoring run of a pre-v2 row comes from the stored inputs, via the
    # SELECT's COALESCE; the fake returns what that expression would.
    assert plan["scoring_run_id"] is None


@pytest.mark.asyncio
async def test_a_pre_v2_watch_row_has_no_trigger() -> None:
    legacy = fake.watch_row(**fake.V2_NULLS)
    payload = await service.read_current_v2(fake.FakeDb([legacy]), "kr")
    (plan,) = payload["plans"]
    assert plan["state"] == "watch"
    assert plan["trigger"] is None
    assert plan["order_price"] is None
    assert plan["expiry"] is None


@pytest.mark.asyncio
async def test_a_long_horizon_row_carries_the_review_fields() -> None:
    long_row = _stored(
        horizon="long",
        side="reduce",
        judgement="reduce",
        thesis_state="weakened",
        next_review_date=datetime(2026, 12, 16).date(),
    )
    payload = await service.read_current_v2(fake.FakeDb([long_row]), "kr")
    LevelPlansResponseV2(**payload)
    (plan,) = payload["plans"]
    assert plan["side"] == "reduce"
    assert plan["long_horizon"] == {
        "judgement": "reduce",
        "thesis_state": "weakened",
        "next_review_date": "2026-12-16",
    }


@pytest.mark.asyncio
async def test_no_batch_is_none() -> None:
    class _Empty:
        async def execute(self, statement, params=None):
            return fake._Result(None)

    assert await service.read_current_v2(_Empty(), "kr") is None


# --- v1 stays byte for byte ---------------------------------------------------


@pytest.mark.asyncio
async def test_the_v1_read_is_unchanged_byte_for_byte() -> None:
    """Payload and route body captured from origin/main before this change."""
    golden = json.loads(GOLDEN.read_text())
    db = fake.FakeDb([fake.row(), fake.watch_row()])
    payload = await service.read_current(db, "kr")
    assert json.dumps(payload, sort_keys=True, indent=2) == json.dumps(
        golden["payload"], sort_keys=True, indent=2
    )
    assert LevelPlansResponse(**payload).model_dump_json() == golden["body"]


# --- hk 8003: the rule-bearing mappings -------------------------------------


def _buy(market: str, *, state="active", mock_only=True, cutoff=fake.CUTOFF):
    return v2.derive_buy(
        market=market,
        state=state,
        buy_limit_price=LIMIT if state == "active" else None,
        buy_max_price=MAX if state == "active" else None,
        quantity=Decimal("150") if state == "active" else None,
        mock_only=mock_only,
        cutoff_at=cutoff,
    )


@pytest.mark.parametrize("market", vocabulary.MARKETS)
def test_the_buy_mapping_names_the_v2_rule_on_every_market(market: str) -> None:
    fields = _buy(market)
    assert (market, fields.venue, fields.session) in vocabulary.MARKET_VENUE_SESSIONS
    assert fields.rule_version == "level-plan-v2-rule-1"
    assert fields.trigger_kind == "ask_at_or_below"
    assert fields.price_method == "limit_at_plan"
    assert fields.trigger_params["session"] == fields.session
    assert fields.trigger_params["venue"] == fields.venue
    assert fields.trigger_params["max_quote_age_seconds"] == "5"
    assert (fields.price_lower, fields.price_upper) == (LIMIT, MAX)


def test_a_watch_buy_has_no_trigger_and_no_order_price() -> None:
    fields = _buy("kr", state="watch")
    assert fields.rule_version == "level-plan-v2-rule-1"
    assert (fields.trigger_kind, fields.price_method) == (None, None)
    assert (fields.price_lower, fields.price_upper) == (None, None)


def test_the_hk_8002_mapping_is_kept_for_rows_stored_before_v2() -> None:
    legacy = _derive("kr")
    assert legacy.rule_version == "level-plan-v1"
    assert legacy.trigger_kind == "price_at_or_below"
    assert legacy.price_method == "limit_zone"


def test_the_reduce_mapping_carries_both_legs_and_needs_the_held_quantity() -> None:
    from app.services.level_plans.trigger_rules import RuleRefused

    kwargs = {
        "market": "kr",
        "target": Decimal("10900"),
        "stop": Decimal("9500"),
        "quantity": Decimal("100"),
        "mock_only": True,
        "cutoff_at": fake.CUTOFF,
    }
    fields = v2.derive_reduce(held_quantity=Decimal("100"), **kwargs)
    assert fields.side == "reduce"
    assert fields.horizon == "short"
    assert fields.trigger_kind == "bid_target_or_stop"
    assert fields.trigger_params["target_price"] == "10900"
    assert fields.trigger_params["stop_price"] == "9500"
    assert fields.trigger_params["min_bid_depth"] == "100"
    assert (fields.price_method, fields.price_lower, fields.price_upper) == (
        "limit_at_bid",
        Decimal("9410"),  # stop 9500 less 100 bp, on the KRX tick grid
        Decimal("10900"),
    )
    assert fields.price_params == {"stop_price": "9500", "max_slippage_bps": "100"}
    with pytest.raises(RuleRefused):
        v2.derive_reduce(held_quantity=None, **kwargs)
    with pytest.raises(RuleRefused):
        v2.derive_reduce(held_quantity=Decimal("99"), **kwargs)


def test_a_long_horizon_hold_has_no_order_and_a_review_date() -> None:
    fields = v2.derive_long_hold(
        market="kr",
        thesis_state="intact",
        cutoff_at=fake.CUTOFF,
        session_date=date(2026, 12, 2),
        mock_only=True,
    )
    assert (fields.side, fields.horizon) == ("reduce", "long")
    assert (fields.judgement, fields.thesis_state) == ("hold", "intact")
    assert fields.next_review_date == "2026-12-16"
    assert fields.trigger_kind is None
    assert fields.price_method is None


@pytest.mark.asyncio
async def test_a_stored_long_hold_is_served_as_a_watch_row_with_its_judgement() -> None:
    fields = v2.derive_long_hold(
        market="kr",
        thesis_state="intact",
        cutoff_at=fake.CUTOFF,
        session_date=date(2026, 12, 2),
        mock_only=True,
    )
    stored = fake.watch_row(
        **{
            **fake.V2_NULLS,
            "scoring_run_id": fake.RUN_ID,
            "session": fields.session,
            "venue": fields.venue,
            "account_type": fields.account_type,
            "side": fields.side,
            "rule_version": fields.rule_version,
            "horizon": fields.horizon,
            "judgement": fields.judgement,
            "thesis_state": fields.thesis_state,
            "next_review_date": datetime(2026, 12, 16).date(),
        }
    )
    stored.reason_code = "long_horizon_hold"
    stored.rationale_codes = ["long_horizon_hold"]
    payload = await service.read_current_v2(fake.FakeDb([stored]), "kr")
    LevelPlansResponseV2(**payload)
    (plan,) = payload["plans"]
    assert plan["state"] == "watch"
    assert plan["trigger"] is None
    assert plan["order_price"] is None
    assert plan["long_horizon"] == {
        "judgement": "hold",
        "thesis_state": "intact",
        "next_review_date": "2026-12-16",
    }


@pytest.mark.asyncio
async def test_a_stored_v2_rule_row_is_served_in_the_contract_shape() -> None:
    fields = _buy("kr")
    stored = _stored(
        rule_version=fields.rule_version,
        trigger_kind=fields.trigger_kind,
        trigger_params=fields.trigger_params,
        price_method=fields.price_method,
    )
    payload = await service.read_current_v2(fake.FakeDb([stored]), "kr")
    LevelPlansResponseV2(**payload)
    (plan,) = payload["plans"]
    assert plan["trigger"]["kind"] == "ask_at_or_below"
    assert plan["trigger"]["params"]["session"] == "krx_regular"
    assert plan["order_price"]["method"] == "limit_at_plan"
    assert plan["rule_version"] == "level-plan-v2-rule-1"


@pytest.mark.asyncio
async def test_a_row_serves_its_scoring_rank_and_the_reduce_price_params() -> None:
    fields = v2.derive_reduce(
        market="kr",
        target=Decimal("10900"),
        stop=Decimal("9500"),
        quantity=Decimal("100"),
        held_quantity=Decimal("100"),
        mock_only=True,
        cutoff_at=fake.CUTOFF,
    )
    stored = _stored(
        side="reduce",
        rule_version=fields.rule_version,
        trigger_kind=fields.trigger_kind,
        trigger_params=fields.trigger_params,
        price_method=fields.price_method,
        price_lower=fields.price_lower,
        price_upper=fields.price_upper,
        price_params=fields.price_params,
        scoring_board="sell",
        scoring_rank=2,
        scoring_score="0.8400",
    )
    payload = await service.read_current_v2(fake.FakeDb([stored]), "kr")
    LevelPlansResponseV2(**payload)
    (plan,) = payload["plans"]
    assert (plan["scoring_board"], plan["scoring_rank"], plan["scoring_score"]) == (
        "sell",
        2,
        "0.8400",
    )
    assert plan["order_price"] == {
        "method": "limit_at_bid",
        "lower_bound": "9410",
        "upper_bound": "10900",
        "params": {"stop_price": "9500", "max_slippage_bps": "100"},
    }
    # a plan that did not come from a run has no rank
    legacy = await service.read_current_v2(fake.FakeDb([_stored()]), "kr")
    assert legacy["plans"][0]["scoring_rank"] is None


def test_the_review_date_counts_from_the_session_date_not_the_utc_date() -> None:
    # 07:52 KST on 2026-12-03 is still 2026-12-02 in UTC
    cutoff = datetime(2026, 12, 3, 7, 52, tzinfo=v2._KST).astimezone(UTC)
    fields = v2.derive_long_hold(
        market="kr",
        thesis_state="intact",
        cutoff_at=cutoff,
        session_date=date(2026, 12, 3),
        mock_only=True,
    )
    assert fields.next_review_date == "2026-12-17"


@pytest.mark.parametrize("thesis", ["weakened", "broken"])
def test_a_long_row_without_an_order_is_hold_only(thesis) -> None:
    from app.services.level_plans.trigger_rules import RuleRefused

    with pytest.raises(RuleRefused):
        v2.derive_long_hold(
            market="kr",
            thesis_state=thesis,
            cutoff_at=fake.CUTOFF,
            session_date=date(2026, 12, 2),
            mock_only=True,
        )


def test_a_held_symbol_that_cannot_be_planned_is_a_reduce_side_watch_row() -> None:
    fields = v2.derive_reduce_watch(market="kr", mock_only=True, cutoff_at=fake.CUTOFF)
    assert (fields.side, fields.horizon) == ("reduce", "short")
    assert fields.rule_version == "level-plan-v2-rule-1"
    # no trigger and no order price: nothing can start an order from this row
    assert (fields.trigger_kind, fields.price_method) == (None, None)
    assert (fields.judgement, fields.thesis_state, fields.next_review_date) == (
        None,
        None,
        None,
    )


def test_the_writer_takes_the_v2_fields_a_plan_carries_else_the_buy_rule() -> None:
    import inspect

    from app.services.level_plans import store

    source = inspect.getsource(store.insert_batch)
    # a held symbol's reduce/hold/watch row arrives with its fields fixed; every
    # other plan gets the buy rule (the hk 8002 sell-board mapping is gone)
    assert "plan.v2 or v2.derive_buy(" in source
    assert "derive_for_store" not in source
    assert "scoring_board" not in source


def test_an_active_buy_missing_a_number_is_left_for_the_table_to_reject() -> None:
    fields = v2.derive_buy(
        market="kr",
        state="active",
        buy_limit_price=None,
        buy_max_price=MAX,
        quantity=Decimal("1"),
        mock_only=True,
        cutoff_at=fake.CUTOFF,
    )
    assert (fields.trigger_kind, fields.price_method) == (None, None)


# ---- hk 8024: the held block is served and typed ----------------------------


@pytest.mark.asyncio
async def test_a_held_symbols_basis_is_served_with_its_row() -> None:
    from app.schemas.level_plans_v2 import LevelPlanRowV2

    held = {
        "decision": "reduce",
        "reason": None,
        "table": {
            "cost_bps": "25",
            "min_net_return": "0.02",
            "max_slippage_bps": "100",
            "prior_high_bars": "20",
        },
        "quantity": {
            "held": "120",
            "accounts": [{"account_ref": "kis:aaaaaaaaaaaaaaaa", "quantity": "120"}],
            "reserved_sell": "20",
            "reservation_state": "known",
            "reservation_reason": None,
            "planned": "100",
        },
    }
    db = fake.FakeDb(
        [
            _stored(
                side="reduce",
                horizon="short",
                session="krx_regular",
                venue="KRX",
                account_type="mock",
                rule_version="level-plan-v2-rule-1",
                trigger_kind="bid_target_or_stop",
                trigger_params={"target_price": "10900"},
                price_method="limit_at_bid",
                price_lower=Decimal("9650"),
                price_upper=Decimal("10900"),
                price_params={"stop_price": "9740", "max_slippage_bps": "100"},
                buy_limit_price=None,
                buy_max_price=None,
                held=held,
            )
        ]
    )
    body = await service.read_current_v2(db, "kr")
    row = body["plans"][0]
    assert row["held"] == held
    assert row["side"] == "reduce" and row["order_price"]["method"] == "limit_at_bid"
    # the server model accepts what the reader serves
    LevelPlanRowV2(**row)


@pytest.mark.asyncio
async def test_a_buy_side_row_has_no_held_block() -> None:
    db = fake.FakeDb([_stored()])
    body = await service.read_current_v2(db, "kr")
    assert body["plans"][0]["held"] is None


def test_the_batch_and_point_in_time_v1_reads_leave_a_reduce_row_out() -> None:
    """hk 8024: v1 is a buy-zone shape without ``side``; a reduce row has no buy zone.

    hk 8541: the run-derived read is no longer one of these — it serves both
    sides, with ``side`` on every plan (:func:`test_the_run_derived_read_serves_both_sides`).
    """
    for name in ("_ROWS", "_AS_OF"):
        sql = " ".join(str(getattr(service, name)).split())
        assert "side IS DISTINCT FROM 'reduce'" in sql, name
    # the v2 read is the one that serves it
    assert "side IS DISTINCT FROM" not in " ".join(str(service._ROWS_V2).split())


def test_the_run_derived_read_serves_both_sides() -> None:
    """hk 8541: a sell board row takes the reduce plan, never the buy plan."""
    sql = " ".join(str(service._DERIVED).split())
    assert "side IS DISTINCT FROM 'reduce'" not in sql
    # one row per (symbol, side), newest first, so the caller can match a board row
    assert "DISTINCT ON" not in sql
    assert "COALESCE(level_plans.side, 'buy')" in sql
    assert "inputs->>'scoring_row_kind' AS scoring_row_kind" in sql


def test_the_run_derived_read_qualifies_the_columns_it_joins() -> None:
    """hk 8541: ``level_plans`` and ``level_plan_batches`` both have ``id``.

    An unqualified ``id`` in the joined select list is ambiguous (SQLSTATE
    42702), so every ``/runs/{id}`` request fails; the columns are qualified.
    """
    sql = " ".join(str(service._DERIVED).split())
    select = sql.partition(" FROM ")[0]
    assert "SELECT level_plans.id" in select
    assert "SELECT id," not in select
